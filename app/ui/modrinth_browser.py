"""
Modrinth Mod Browser — Neo-Modern UI for ZeroBlockBridge.

Integrated as a tab within the main console area. Provides search,
version filtering, one-click install, update checking, installed mod
management, and .mrpack modpack import for Modrinth-hosted content.
"""

import customtkinter as ctk
import hashlib
import io
import logging
import os
import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

from PIL import Image

from app.core.app_config import AppConfig
from app.core.constants import BASE_DIR, SERVERS_DIR
from app.services.modrinth import ModrinthClient, ModrinthException
from app.services.mrpack_installer import install_mrpack, MrpackCompatibilityError
from app.services import mod_install_tracker
from app.core.logic import get_server_meta
from app.ui.toast import Toast
from app.ui.ui_components import (
    ToolTip, ZBBDialog, ZBBToplevel, dialog_buttons, dialog_header, ScrollableFrame, themed_menu,
    add_danger_command,
)
from app.ui.formatting import clamp_lines
from app.ui.win_effects import apply_rounded_corners
from app.ui.icons import icon

logger = logging.getLogger(__name__)

_ICON_CACHE: dict[str, ctk.CTkImage] = {}
# Unbounded growth over a long browsing session (many search pages, each mod
# icon cached forever) — cap it. Plain FIFO eviction (dicts preserve
# insertion order) rather than real LRU: good enough for thumbnails, no
# extra dependency needed for it.
_ICON_CACHE_MAX = 300
_ICONS_IN_FLIGHT: set[str] = set()
_ICONS_LOCK = threading.Lock()
_ICON_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="modrinth-icon")
_ICON_DISK_DIR = BASE_DIR / ".zbb_cache" / "modrinth_icons"


def _icon_disk_path(icon_url: str):
    return _ICON_DISK_DIR / (hashlib.md5(icon_url.encode()).hexdigest() + ".png")


def _store_icon(icon_url: str, ctk_img: "ctk.CTkImage") -> None:
    """Insert into the in-memory icon cache, evicting the oldest entries
    once over the cap. Guarded by _ICONS_LOCK — up to 4 icon-fetch worker
    threads can reach here concurrently."""
    with _ICONS_LOCK:
        _ICON_CACHE[icon_url] = ctk_img
        overflow = len(_ICON_CACHE) - _ICON_CACHE_MAX
        for stale_key in list(_ICON_CACHE.keys())[:max(overflow, 0)]:
            del _ICON_CACHE[stale_key]

_PAGE_SIZE = 20
_RENDER_BATCH_SIZE = 2


def _filter_updates_for_selection(updates: list, selected_filenames: set) -> list:
    """Return the subset of check_updates() results matching selected filenames."""
    return [u for u in updates if u.get("filename") in selected_filenames]


def _snapshot_then_apply(create_snapshot: Optional[Callable], server_name: str,
                         updates: list, apply_one: Callable[[dict], bool]) -> tuple[Optional[str], int, int]:
    """Snapshot the server, then apply each update in order.

    Returns (snapshot_error, updated, failed). When the snapshot fails no
    update is applied — updating without a rollback point is exactly the
    false confidence this flow exists to prevent.
    """
    if create_snapshot is None:
        return "Snapshot service unavailable.", 0, 0
    path, error = create_snapshot(server_name)
    if not path:
        return error or "Unknown snapshot error.", 0, 0

    updated, failed = 0, 0
    for update in updates:
        try:
            ok = apply_one(update)
        except Exception as exc:
            logger.warning("Update failed for %s: %s", update.get("filename"), exc)
            ok = False
        if ok:
            updated += 1
        else:
            failed += 1
    return None, updated, failed


class ModrinthBrowser(ctk.CTkFrame):
    """
    Self-contained Modrinth browsing panel.

    Designed to be packed inside a CTkTabview tab. Handles its own
    threading for API calls — never blocks the UI thread.
    """

    OPTIMIZERS_FABRIC = [
        {"slug": "fabric-api", "name": "Fabric API", "description": "Required by Spark and most Fabric mods."},
        {"slug": "lithium", "name": "Lithium", "description": "General-purpose game code optimizer."},
        {"slug": "ferrite-core", "name": "FerriteCore", "description": "Memory usage optimization."},
        {"slug": "krypton", "name": "Krypton", "description": "Optimizes networking stack."},
        {"slug": "spark", "name": "Spark", "description": "Performance profiler for diagnosing lag."},
    ]

    OPTIMIZERS_FORGE = [
        {"slug": "modernfix", "name": "ModernFix", "description": "General performance/memory optimizer."},
        {"slug": "ferrite-core", "name": "FerriteCore", "description": "Memory usage optimization."},
        {"slug": "clumps", "name": "Clumps", "description": "Reduces lag from scattered XP orbs."},
        {"slug": "spark", "name": "Spark", "description": "Performance profiler for diagnosing lag."},
    ]

    _SORT_OPTIONS = {
        "Relevance": "relevance",
        "Downloads": "downloads",
        "Follows": "follows",
        "Newest": "newest",
        "Updated": "updated",
    }

    def __init__(self, master, get_server_info: Callable = None,
                 create_snapshot: Callable = None, is_server_running: Callable = None,
                 on_installed_count: Callable = None, get_join_address: Callable = None, **kwargs):
        """
        Args:
            master: Parent widget (the tab frame).
            get_server_info: Callable returning (server_name, mc_version, loader)
                             for the currently selected server. If None, search
                             still works but install is disabled.
            create_snapshot: Blocking callable (server_name) -> (path, error)
                             that takes a pre-update snapshot. If None, mod
                             updates are refused (no rollback point).
            is_server_running: Callable () -> bool for the currently selected
                             server. If None, running-server checks are skipped
                             (matches prior behavior for any embedder that
                             doesn't wire it up).
        """
        super().__init__(master, fg_color="transparent", **kwargs)
        self.get_server_info = get_server_info
        self.create_snapshot = create_snapshot
        self.is_server_running = is_server_running
        self.on_installed_count = on_installed_count
        # Tunnel address players connect to, when one is online (for the
        # install notes of the "For Players" zip).
        self.get_join_address = get_join_address
        self.client = ModrinthClient()

        # Search state
        self._search_query = ""
        self._search_project_type = "mod"
        self._search_mc_version: Optional[str] = None
        self._search_loader: Optional[str] = None
        self._search_sort = "relevance"
        self._current_page = 0    # 0-based
        self._total_pages = 0
        self._search_total = 0
        self._current_hits: list = []
        self._spinner_job = None
        self._spinner_frame_idx = 0

        # View state: "search" or "installed"
        self._view = "search"

        # Bulk-selection state (F8)
        self._selected_files: set = set()      # installed view — absolute file paths
        self._selected_hits: dict = {}          # search view — slug/project_id -> hit dict
        self._installed_slugs_cache: set = set()  # search view — slugs already installed on target server
        self._pending_updates: dict = {}          # installed view — filename -> update info (auto update check)

        # Render generation — invalidates stale chunked-render callbacks
        self._render_gen = 0
        # Rendered search cards: [card, row, hit, installed] — lets install/
        # uninstall swap just the affected cards instead of rebuilding the page.
        self._cards: list = []
        # True while _current_hits hasn't been fully rendered (e.g. a search
        # landed while the Installed view was open).
        self._results_stale = False

        # Server the panel currently targets, and its installed/updates counts
        # shown on the Installed button.
        self._context_key = None
        self._installed_count = 0
        self._update_count = 0
        self._updates_by_project: dict = {}  # project_id -> check_updates() entry
        self._desc_font = None
        self._search_context_dirty = False

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_search_bar()
        self._build_results_area()
        self._build_pagination_bar()

        # Defer popular mods load until the tab is first shown
        self._popular_loaded = False
        # Bumped by every search; a response whose number is stale (the user
        # searched again or switched server meanwhile) is dropped.
        self._search_seq = 0
        self.bind("<Visibility>", self._on_first_shown)

    # ------------------------------------------------------------------
    # Server context helper (M.1)
    # ------------------------------------------------------------------
    def _resolve_server_context(self) -> Optional[tuple[str, str, str]]:
        """Return (server_name, mc_version, loader) or None."""
        if not self.get_server_info:
            return None
        try:
            info = self.get_server_info()
            if info:
                return info
        except Exception as exc:
            logger.debug("get_server_info failed: %s", exc)
        return None

    def _server_is_running(self) -> bool:
        if not self.is_server_running:
            return False
        try:
            return bool(self.is_server_running())
        except Exception as exc:
            logger.debug("is_server_running failed: %s", exc)
            return False

    def _warn_server_running(self) -> None:
        self._set_status("Stop the server before changing mods/plugins.", kind="error")
        ZBBDialog.info(
            self.winfo_toplevel(), "Server Running",
            "Stop the server before installing, updating, or removing mods/plugins.\n\n"
            "Files in use by the running server can't be safely changed.",
        )

    def _resolve_install_context(self) -> Optional[tuple[str, str, str]]:
        """Server context for install actions — blocks engines that can't load content."""
        ctx = self._resolve_server_context()
        if not ctx:
            self._set_status("Select a server first.", kind="warning")
            return None
        _, _, loader = ctx
        if loader is None:
            msg = ("Vanilla servers can't load mods or plugins.\n\n"
                   "Create a Fabric or Forge server for mods, "
                   "or Paper/Purpur for plugins.")
            self._set_status("Vanilla servers can't load mods or plugins.", kind="error")
            ZBBDialog.info(self.winfo_toplevel(), "Vanilla Server", msg)
            return None
        if self._server_is_running():
            self._warn_server_running()
            return None
        return ctx

    def refresh_server_context(self):
        """Update the context banner + type filter for the selected server,
        and reload whatever the panel shows when the target server changed."""
        self._update_context_banner()
        ctx = self._resolve_server_context()
        if ctx == self._context_key:
            return
        first = self._context_key is None and not self._popular_loaded
        self._context_key = ctx
        self._installed_count, self._update_count = 0, 0
        self._updates_by_project = {}
        self._refresh_installed_counter(check_updates=True)
        if first:
            return
        # Results were filtered for (and marked installed against) the previous
        # server: reload them for the new one.
        if self._view == "installed":
            self._render_installed()
            self._search_context_dirty = True  # re-fetch on the way back to Explore
        elif self._popular_loaded:
            self._reload_search()

    def _reload_search(self):
        """Re-run the current search (or the popular list) for the current server."""
        self._search_context_dirty = False
        if not self._search_query and self._search_sort == "downloads":
            self._load_popular_mods()
        else:
            self._run_search()

    def _update_context_banner(self):
        ctx = self._resolve_server_context()
        if not ctx:
            self.lbl_context.configure(
                text="No server selected — select a server to install content.",
                text_color=AppConfig.COLOR_TEXT_NOTE,
            )
            self._apply_type_options(None)
            self._type_tooltip.text = "Select a server to enable all content types."
            self._opt_tooltip.text = (
                "Fabric: Fabric API, Lithium, FerriteCore, Krypton, Spark\n"
                "Forge: ModernFix, FerriteCore, Clumps, Spark"
            )
            return
        server_name, mc_version, loader = ctx
        engine = (loader or "vanilla").title()
        if loader is None:
            self.lbl_context.configure(
                text=f"{server_name} · Vanilla {mc_version} — vanilla can't load mods or plugins",
                text_color=AppConfig.COLOR_STATUS_STARTING,
                image=icon("warning", 13, AppConfig.COLOR_STATUS_STARTING), compound="left",
            )
            self._type_tooltip.text = (
                "Vanilla servers can't load mods/plugins — "
                "use Fabric/Forge for mods or Paper/Purpur for plugins."
            )
            self._opt_tooltip.text = "Vanilla servers can't load the Optimizer Bundle."
        else:
            self.lbl_context.configure(
                text=f"Installing to: {server_name} · {engine} · Minecraft {mc_version}",
                text_color=AppConfig.COLOR_TEXT_GRAY, image=None, compound="center",
            )
            self._type_tooltip.text = f"Content types filtered for {engine}."
            if loader == "fabric":
                self._opt_tooltip.text = "Fabric: Fabric API, Lithium, FerriteCore, Krypton, Spark"
            elif loader == "forge":
                self._opt_tooltip.text = "Forge: ModernFix, FerriteCore, Clumps, Spark"
            else:
                self._opt_tooltip.text = f"Optimizer Bundle isn't available for {engine}."
        self._apply_type_options(loader)

    def _apply_type_options(self, loader: Optional[str]):
        """Restrict the project-type filter to what the engine can actually load."""
        if loader in ("fabric", "forge"):
            values, default = ["mod", "modpack"], "mod"
        elif loader in ("paper", "purpur", "spigot"):
            values, default = ["plugin"], "plugin"
        else:
            values, default = ["mod", "plugin", "modpack", "resourcepack", "shader"], "mod"
        self.combo_type.configure(values=values)
        if self.combo_type.get() not in values:
            self.combo_type.set(default)

    # ------------------------------------------------------------------
    # Layout: Search Bar
    # ------------------------------------------------------------------
    def _build_search_bar(self):
        bar = ctk.CTkFrame(self, corner_radius=AppConfig.RADIUS_CARD,
                           fg_color=(AppConfig.COLOR_BG_LIGHT, AppConfig.COLOR_BG_DARK))
        bar.grid(row=0, column=0, sticky="ew", padx=0, pady=(0, 8))
        bar.grid_columnconfigure(1, weight=1)  # search entry soaks up leftover width

        lbl_icon = ctk.CTkLabel(bar, text="", image=icon("search", 15))
        lbl_icon.grid(row=0, column=0, padx=(12, 4), pady=(8, 6))

        self.entry_search = ctk.CTkEntry(
            bar,
            placeholder_text="Search Modrinth…",
            corner_radius=AppConfig.RADIUS_INPUT,
            height=28,
            width=220,
            font=AppConfig.FONT_BODY_SMALL,
            border_width=0,
            fg_color=(AppConfig.COLOR_BG_CARD_LIGHT, AppConfig.COLOR_BG_CARD_DARK),
        )
        self.entry_search.grid(row=0, column=1, sticky="ew", padx=4, pady=(8, 6))
        self.entry_search.bind("<Return>", self._on_search)

        _combo_style = dict(
            corner_radius=AppConfig.RADIUS_BTN, border_width=1,
            border_color=(AppConfig.COLOR_BORDER_LIGHT, AppConfig.COLOR_BORDER_DARK),
            fg_color=(AppConfig.COLOR_BG_CARD_LIGHT, AppConfig.COLOR_BG_CARD_DARK),
            text_color=AppConfig.COLOR_TEXT_PRIMARY,
            button_color=AppConfig.COLOR_BTN_PRIMARY, button_hover_color=AppConfig.COLOR_BTN_PRIMARY_HOVER,
            dropdown_fg_color=(AppConfig.COLOR_BG_CARD_LIGHT, AppConfig.COLOR_BG_CARD_DARK),
            dropdown_text_color=AppConfig.COLOR_TEXT_PRIMARY,
            dropdown_hover_color=AppConfig.COLOR_BTN_PRIMARY,
            font=AppConfig.FONT_BODY_SMALL,
            state="readonly",
        )

        # Filter: Project type
        self.combo_type = ctk.CTkComboBox(
            bar,
            values=["mod", "plugin", "modpack", "resourcepack", "shader"],
            width=120, height=28,
            command=self._on_filter_changed,
            **_combo_style,
        )
        self.combo_type.set("mod")
        self.combo_type.grid(row=0, column=2, padx=4, pady=(8, 6))
        self.combo_type._entry.bind("<Button-1>", lambda e: self.combo_type._open_dropdown_menu())
        self.combo_type._entry.configure(cursor="arrow")
        self._type_tooltip = ToolTip(self.combo_type._entry, "Select a server to enable all content types.")

        # Sort dropdown (M.7)
        self.combo_sort = ctk.CTkComboBox(
            bar,
            values=list(self._SORT_OPTIONS.keys()),
            width=115, height=28,
            command=self._on_filter_changed,
            **_combo_style,
        )
        self.combo_sort.set("Relevance")
        self.combo_sort.grid(row=0, column=3, padx=4, pady=(8, 6))
        self.combo_sort._entry.bind("<Button-1>", lambda e: self.combo_sort._open_dropdown_menu())
        self.combo_sort._entry.configure(cursor="arrow")

        # Search button
        self.btn_search = ctk.CTkButton(
            bar, text="Search", width=80, height=28,
            corner_radius=AppConfig.RADIUS_BTN,
            fg_color=AppConfig.COLOR_BTN_PRIMARY, hover_color=AppConfig.COLOR_BTN_PRIMARY_HOVER,
            text_color=AppConfig.COLOR_TEXT_ON_ACCENT, font=AppConfig.FONT_LABEL_SMALL,
            command=self._on_search,
        )
        self.btn_search.grid(row=0, column=4, padx=4, pady=(8, 6))

        # Installed toggle button (M.6) — most frequently used, same row as search
        self.btn_installed = ctk.CTkButton(
            bar, text="Installed", width=110, height=28, compound="right",
            corner_radius=AppConfig.RADIUS_BTN,
            fg_color=AppConfig.COLOR_BTN_GHOST, hover_color=AppConfig.COLOR_BTN_GHOST_HOVER,
            text_color=AppConfig.COLOR_TEXT_PRIMARY, font=AppConfig.FONT_BADGE,
            command=self._toggle_installed_view,
        )
        self.btn_installed.grid(row=0, column=5, padx=(4, 12), pady=(8, 6))
        self._installed_tooltip = ToolTip(self.btn_installed, "")

        # Thin separator between search row and context/actions row
        separator = ctk.CTkFrame(
            bar, height=1, fg_color=(AppConfig.COLOR_BORDER_LIGHT, AppConfig.COLOR_BORDER_DARK),
        )
        separator.grid(row=1, column=0, columnspan=6, sticky="ew", padx=12, pady=(0, 0))

        # Row 2: server context + secondary action
        actions_row = ctk.CTkFrame(bar, fg_color="transparent")
        actions_row.grid(row=2, column=0, columnspan=6, sticky="ew", padx=12, pady=(6, 8))

        # Server context banner — which server/engine installs will target
        self.lbl_context = ctk.CTkLabel(
            actions_row, text="No server selected — select a server to install content.",
            font=AppConfig.FONT_BODY_SMALL, text_color=AppConfig.COLOR_TEXT_NOTE,
            anchor="w",
        )
        self.lbl_context.pack(side="left", fill="x", expand=True)

        # Optimizer bundle button
        self.btn_opt = ctk.CTkButton(
            actions_row, text="Optimizers", image=icon("bolt", 12, AppConfig.COLOR_TEXT_ON_ACCENT), width=90, height=28,
            corner_radius=AppConfig.RADIUS_BTN,
            fg_color=AppConfig.COLOR_BTN_WARNING, hover_color=AppConfig.COLOR_BTN_WARNING_HOVER,
            text_color=AppConfig.COLOR_TEXT_ON_ACCENT, font=AppConfig.FONT_LABEL_SMALL,
            command=self._on_install_optimizers,
        )
        self.btn_opt.pack(side="right")
        # Which mods players need on their own game + a zip to send them.
        self.btn_player_mods = ctk.CTkButton(
            actions_row, text="For Players", image=icon("user", 12), width=100, height=28,
            corner_radius=AppConfig.RADIUS_BTN, fg_color=AppConfig.COLOR_BTN_GHOST,
            hover_color=AppConfig.COLOR_BTN_GHOST_HOVER, text_color=AppConfig.COLOR_TEXT_PRIMARY,
            font=AppConfig.FONT_LABEL_SMALL, command=self._on_player_mods,
        )
        self.btn_player_mods.pack(side="right", padx=(0, 8))
        ToolTip(self.btn_player_mods,
                "See which mods players must install to join,\nand save them as a zip to share")
        self._opt_tooltip = ToolTip(
            self.btn_opt,
            "Fabric: Fabric API, Lithium, FerriteCore, Krypton, Spark\n"
            "Forge: ModernFix, FerriteCore, Clumps, Spark",
        )

    # ------------------------------------------------------------------
    # Layout: Results Area (scrollable)
    # ------------------------------------------------------------------
    def _build_results_area(self):
        results_container = ctk.CTkFrame(self, fg_color="transparent")
        self._results_container = results_container
        results_container.grid(row=1, column=0, sticky="nsew", padx=0, pady=0)
        results_container.grid_columnconfigure(0, weight=1)
        results_container.grid_rowconfigure(0, weight=1)

        list_style = dict(
            corner_radius=AppConfig.RADIUS_CARD,
            # Light: white cards on a tinted list (white-on-white hid every card).
            fg_color=(AppConfig.COLOR_BG_SIDEBAR_LIGHT, AppConfig.COLOR_BG_SIDEBAR_DARK),
            border_width=1,
            border_color=(AppConfig.COLOR_BORDER_LIGHT, AppConfig.COLOR_BORDER_DARK),
        )
        # Search results and the Installed list are stacked in the same cell and
        # switching views raises one over the other. Both stay mapped and laid
        # out, so a switch is a plain repaint — re-mapping (grid_remove/grid)
        # makes every CTk widget redraw itself visibly, one after another.
        self.installed_frame = ScrollableFrame(results_container, **list_style)
        self.installed_frame.grid(row=0, column=0, sticky="nsew", padx=0, pady=0)
        self.installed_frame.grid_columnconfigure(0, weight=1)

        self.results_frame = ScrollableFrame(results_container, **list_style)
        self.results_frame.grid(row=0, column=0, sticky="nsew", padx=0, pady=0)
        self.results_frame.grid_columnconfigure(0, weight=1)

        # Cover styled like an empty list: hides a page while it is fetched and
        # built, so cards never pop in one batch (or one widget) at a time.
        self._loading_overlay = ctk.CTkFrame(results_container, **list_style)
        self._loading_lbl = ctk.CTkLabel(
            self._loading_overlay, text="",
            text_color=AppConfig.COLOR_TEXT_NOTE, font=AppConfig.FONT_BODY,
        )
        self._loading_lbl.place(relx=0.5, rely=0.4, anchor="center")

        # One resize handler adjusts every visible description's wraplength
        # (was: one <Configure> bind per card -- 20 relayouts per resize tick).
        self._desc_labels = []
        self._desc_wraplength = 500
        self._resize_job = None
        results_container.bind("<Configure>", self._on_results_resize)

        self._show_placeholder("Search for mods on Modrinth to get started.\nResults will appear here.")
        # Popular mods load as soon as the tab is shown: start covered so the
        # placeholder never flashes before the list.
        self._show_loading("Loading mods")

    # Local re-renders (Installed list refresh) usually finish before this, so
    # they show no "Loading…" flash; network loads show the spinner at once.
    _SPINNER_DELAY_MS = 250

    def _show_loading(self, text: str, delay_spinner: bool = False):
        if self._loading_overlay.winfo_manager() == "place" and self._spinner_job is not None:
            # Already covering (fetch -> render): keep the spinner going.
            self._loading_overlay.lift()
            return
        self._stop_spinner()
        self._loading_lbl.configure(text="")
        # Anchor to the fixed container, NOT the scrollable frame: the scroll
        # frame's inner widget follows content height and scroll offset, so an
        # overlay placed in_ it lands off-viewport (or collapses to ~0px once
        # the old cards are destroyed) and the spinner is never seen.
        self._loading_overlay.place(in_=self._results_container, relx=0, rely=0,
                                    relwidth=1, relheight=1)
        self._loading_overlay.lift()
        if delay_spinner:
            self._spinner_job = self.after(
                self._SPINNER_DELAY_MS, lambda: self._animate_spinner(self._loading_lbl, text))
        else:
            self._animate_spinner(self._loading_lbl, text)

    def _hide_loading(self):
        self._stop_spinner()
        self._loading_overlay.place_forget()

    @staticmethod
    def _raise_list(frame) -> None:
        frame._parent_frame.tkraise()

    def _reveal_when_drawn(self, gen: int, frame=None):
        """Show freshly built rows only once they are laid out and drawn.

        CTk widgets draw themselves from <Configure>, i.e. after geometry is
        computed; revealing earlier showed an empty list, then every row
        popping in. Rows built beneath the visible list (or the cover) are
        drawn without being seen, and the swap is a single repaint.
        """
        self.update_idletasks()

        def _reveal():
            if gen != self._render_gen:
                return
            if frame is not None:
                self._raise_list(frame)
            self._hide_loading()
        self.after(0, _reveal)

    def _on_results_resize(self, event):
        if self._resize_job is not None:
            self.after_cancel(self._resize_job)
        self._resize_job = self.after(120, lambda w=event.width: self._apply_wraplength(w))

    def _apply_wraplength(self, width: int):
        self._resize_job = None
        wl = max(280, width - 300)
        if abs(wl - self._desc_wraplength) < 20:
            return
        self._desc_wraplength = wl
        self._desc_labels = [lbl for lbl in self._desc_labels if lbl.winfo_exists()]
        for lbl in self._desc_labels:
            lbl.configure(wraplength=wl, text=self._clamp_description(getattr(lbl, "full_text", ""), wl))

    def _clamp_description(self, text: str, wraplength: int) -> str:
        """At most 2 lines, so every card has the same height budget."""
        if self._desc_font is None:
            import tkinter.font as tkfont
            family, size = AppConfig.FONT_BODY_SMALL[0], AppConfig.FONT_BODY_SMALL[1]
            # Negative size = pixels, the unit CTk uses for its scaled fonts.
            self._desc_font = tkfont.Font(family=family, size=-size)
        return clamp_lines(text, self._desc_font.measure, wraplength, max_lines=2)

    _SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]

    def _show_placeholder(self, text: str, spinner: bool = False):
        self._hide_loading()
        self._cards = []
        for w in self.results_frame.winfo_children():
            w.destroy()
        lbl = ctk.CTkLabel(
            self.results_frame, text=text,
            text_color=AppConfig.COLOR_TEXT_NOTE,
            font=AppConfig.FONT_BODY,
            justify="center",
        )
        lbl.grid(row=0, column=0, pady=60, padx=20)
        if spinner:
            self._animate_spinner(lbl, text)

    def _animate_spinner(self, lbl, base_text: str):
        if not lbl.winfo_exists():
            return
        frame = self._SPINNER_FRAMES[self._spinner_frame_idx % len(self._SPINNER_FRAMES)]
        self._spinner_frame_idx += 1
        lbl.configure(text=f"{frame} {base_text}")
        self._spinner_job = self.after(80, lambda: self._animate_spinner(lbl, base_text))

    def _show_retry_ui(self):
        self._hide_loading()
        self._cards = []
        for w in self.results_frame.winfo_children():
            w.destroy()
        ctk.CTkLabel(
            self.results_frame, text="Could not load mods — check your internet connection.",
            text_color=AppConfig.COLOR_STATUS_ERROR,
            font=AppConfig.FONT_BODY, justify="center",
        ).grid(row=0, column=0, pady=(60, 8), padx=20)
        btn = ctk.CTkButton(
            self.results_frame, text="Retry",
            fg_color=AppConfig.COLOR_BTN_PRIMARY,
            hover_color=AppConfig.COLOR_BTN_PRIMARY_HOVER,
            corner_radius=AppConfig.RADIUS_BTN, height=32,
            text_color=AppConfig.COLOR_TEXT_ON_ACCENT,
            font=AppConfig.FONT_LABEL_SMALL,
            command=self._load_popular_mods,
        )
        btn.grid(row=1, column=0)

    def _stop_spinner(self):
        if self._spinner_job is not None:
            self.after_cancel(self._spinner_job)
            self._spinner_job = None
        self._spinner_frame_idx = 0

    # ------------------------------------------------------------------
    # Layout: Pagination bar (classic Prev/Next)
    # ------------------------------------------------------------------
    def _build_pagination_bar(self):
        # Single persistent footer shared by both views: status line always
        # visible; the search view shows paging + Install Selected, the
        # Installed view its bulk actions, in the same slot and height so the
        # list above never changes size when switching.
        self.pagination_bar = ctk.CTkFrame(self, corner_radius=AppConfig.RADIUS_CARD,
                                           fg_color=(AppConfig.COLOR_BG_LIGHT, AppConfig.COLOR_BG_DARK))
        self.pagination_bar.grid(row=2, column=0, sticky="ew", padx=0, pady=(8, 0))

        _btn = dict(height=28, corner_radius=AppConfig.RADIUS_BTN, font=AppConfig.FONT_LABEL_SMALL)

        self._pagination_controls = ctk.CTkFrame(self.pagination_bar, fg_color="transparent")

        self.btn_prev = ctk.CTkButton(
            self._pagination_controls, text="Prev", image=icon("chevron_left", 12), width=84,
            fg_color=AppConfig.COLOR_BTN_PRIMARY, hover_color=AppConfig.COLOR_BTN_PRIMARY_HOVER,
            text_color=AppConfig.COLOR_TEXT_ON_ACCENT,
            command=self._on_prev_page, state="disabled", **_btn,
        )
        self.btn_prev.pack(side="left")

        self.lbl_page = ctk.CTkLabel(
            self._pagination_controls, text="", width=120,
            font=AppConfig.FONT_SUBHEADING,
            text_color=AppConfig.COLOR_TEXT_GRAY,
        )
        self.lbl_page.pack(side="left", padx=8)

        self.btn_next = ctk.CTkButton(
            self._pagination_controls, text="Next", image=icon("chevron_right", 12), compound="right", width=84,
            fg_color=AppConfig.COLOR_BTN_PRIMARY, hover_color=AppConfig.COLOR_BTN_PRIMARY_HOVER,
            text_color=AppConfig.COLOR_TEXT_ON_ACCENT,
            command=self._on_next_page, state="disabled", **_btn,
        )
        self.btn_next.pack(side="left")

        self.btn_install_selected = ctk.CTkButton(
            self.pagination_bar, text="Install Selected (0)", width=150,
            fg_color=AppConfig.COLOR_BTN_GHOST, hover_color=AppConfig.COLOR_MODRINTH_BRAND_HOVER,
            text_color=AppConfig.COLOR_TEXT_PRIMARY, state="disabled",
            command=self._on_install_selected, **_btn,
        )
        self.btn_install_selected.pack(side="right", padx=8, pady=6)

        # Installed-view bulk actions (swapped in by _toggle_installed_view)
        self._btn_select_all = ctk.CTkButton(
            self.pagination_bar, text="Select All", width=90,
            fg_color=AppConfig.COLOR_BTN_GHOST, hover_color=AppConfig.COLOR_BTN_GHOST_HOVER,
            text_color=AppConfig.COLOR_TEXT_PRIMARY,
            command=lambda: self._select_all_installed(self._installed_files), **_btn,
        )
        self._installed_actions = ctk.CTkFrame(self.pagination_bar, fg_color="transparent")
        self._btn_check_updates = ctk.CTkButton(
            self._installed_actions, text="Check Updates", width=120,
            fg_color=AppConfig.COLOR_BTN_WARNING, hover_color=AppConfig.COLOR_BTN_WARNING_HOVER,
            text_color=AppConfig.COLOR_TEXT_ON_ACCENT,
            command=self._on_check_updates, **_btn,
        )
        self._btn_check_updates.pack(side="left")
        self._btn_update_selected = ctk.CTkButton(
            self._installed_actions, text="Update (0)", width=100,
            fg_color=AppConfig.COLOR_BTN_GHOST, hover_color=AppConfig.COLOR_MODRINTH_BRAND_HOVER,
            text_color=AppConfig.COLOR_TEXT_PRIMARY, state="disabled",
            command=self._on_update_selected, **_btn,
        )
        self._btn_update_selected.pack(side="left", padx=(6, 0))
        self._btn_delete_selected = ctk.CTkButton(
            self._installed_actions, text="Delete (0)", width=100,
            fg_color=AppConfig.COLOR_BTN_GHOST, hover_color=AppConfig.COLOR_BTN_DANGER_HOVER,
            text_color=AppConfig.COLOR_TEXT_PRIMARY, state="disabled",
            command=self._on_delete_selected, **_btn,
        )
        self._btn_delete_selected.pack(side="left", padx=(6, 0))
        self._installed_files: list = []

        self.lbl_status = ctk.CTkLabel(
            self.pagination_bar, text="", anchor="w",
            font=AppConfig.FONT_BODY_SMALL, text_color=AppConfig.COLOR_TEXT_GRAY,
        )
        self.lbl_status.pack(side="left", fill="x", expand=True, padx=8, pady=6)
        self._status_tooltip = ToolTip(self.lbl_status, "")

        self.progress_status = ctk.CTkProgressBar(
            self.pagination_bar, mode="indeterminate", height=4,
            width=90, corner_radius=AppConfig.RADIUS_BADGE,
            progress_color=AppConfig.COLOR_MODRINTH_BRAND,
        )

    # ------------------------------------------------------------------
    # Search logic
    # ------------------------------------------------------------------
    def _do_search(self):
        """Fetch _current_page of results and render."""
        self.btn_search.configure(state="disabled")
        self.btn_prev.configure(state="disabled")
        self.btn_next.configure(state="disabled")
        self._show_loading("Loading mods")
        offset = self._current_page * _PAGE_SIZE
        sort = self._search_sort
        self._search_seq += 1
        seq = self._search_seq
        # Read on the Tk thread: the worker must see this search's values.
        query, mc_version = self._search_query, self._search_mc_version
        loader, project_type = self._search_loader, self._search_project_type

        def _search():
            try:
                results = self.client.search(
                    query,
                    mc_version=mc_version,
                    loader=loader,
                    project_type=project_type,
                    limit=_PAGE_SIZE,
                    offset=offset,
                    index=sort,
                )
                hits = results.get("hits", [])
                total = results.get("total_hits", len(hits))
                self.after(0, lambda: self._on_search_done(hits, total, seq))
            except ModrinthException as exc:
                logger.error("Modrinth search failed: %s", exc)
                msg = f"Search failed:\n{exc}"
                self.after(0, lambda m=msg: seq == self._search_seq and self._show_placeholder(m))
            finally:
                self.after(0, lambda: self.btn_search.configure(state="normal"))

        threading.Thread(target=_search, daemon=True).start()

    def _on_search_done(self, hits: list, total: int, seq: int = None):
        if seq is not None and seq != self._search_seq:
            return
        self._current_hits = hits
        self._search_total = total
        self._total_pages = max(1, (total + _PAGE_SIZE - 1) // _PAGE_SIZE)
        self._selected_hits.clear()
        self._update_install_selected_bar()
        self._results_stale = True

        # Cards render immediately with initial-letter badges; icons stream
        # in asynchronously via _queue_icon_fetch (disk-cached after first use).
        self._render_results()
        if not hits:
            self._update_pagination()

    def _on_search(self, event=None):
        self._run_search()

    def _on_filter_changed(self, _choice=None):
        """Sort/type dropdown changed — re-run search immediately, even with an empty query (browse mode)."""
        self._run_search()

    def _run_search(self):
        query = self.entry_search.get().strip()
        project_type = self.combo_type.get()
        sort_label = self.combo_sort.get()
        sort = self._SORT_OPTIONS.get(sort_label, "relevance")

        mc_version = None
        loader = None
        ctx = self._resolve_server_context()
        if ctx:
            _, mc_version, loader = ctx

        self._search_query = query
        self._search_project_type = project_type
        self._search_mc_version = mc_version
        self._search_loader = loader
        self._search_sort = sort
        self._current_page = 0

        if self._view == "installed":
            self._search_context_dirty = False  # this search replaces the stale results
            self._toggle_installed_view()  # switch back to search view

        self._do_search()

    def _on_prev_page(self):
        if self._current_page > 0:
            self._current_page -= 1
            self._do_search()

    def _on_next_page(self):
        if self._current_page < self._total_pages - 1:
            self._current_page += 1
            self._do_search()

    def _update_pagination(self):
        if self._search_total == 0:
            self._pagination_controls.pack_forget()
            return

        # before= restores the original pack order: when the bar is short on
        # space Tk shrinks later-packed widgets first, so a long status line
        # must be the one that gets clipped, not the page controls.
        self._pagination_controls.pack(side="left", padx=(8, 0), pady=6, before=self.lbl_status)
        page_num = self._current_page + 1
        self.lbl_page.configure(text=f"Page {page_num} of {self._total_pages}")
        _ghost = AppConfig.COLOR_BTN_GHOST
        prev_ok = self._current_page > 0
        next_ok = self._current_page < self._total_pages - 1
        self.btn_prev.configure(state="normal" if prev_ok else "disabled",
                                fg_color=AppConfig.COLOR_BTN_PRIMARY if prev_ok else _ghost)
        self.btn_next.configure(state="normal" if next_ok else "disabled",
                                fg_color=AppConfig.COLOR_BTN_PRIMARY if next_ok else _ghost)

    def _on_first_shown(self, event=None):
        self.refresh_server_context()
        if not self._popular_loaded:
            self._popular_loaded = True
            self.after(50, self._load_popular_mods)

    def _load_popular_mods(self):
        mc_version = None
        loader = None
        ctx = self._resolve_server_context()
        if ctx:
            _, mc_version, loader = ctx

        self._show_loading("Loading mods")
        self._search_query = ""
        self._search_project_type = "mod"
        self._search_mc_version = mc_version
        self._search_loader = loader
        self._search_sort = "downloads"
        self._current_page = 0
        self._search_seq += 1
        seq = self._search_seq

        def _do_load():
            try:
                results = self.client.search(
                    "", mc_version=mc_version, loader=loader,
                    project_type="mod", limit=_PAGE_SIZE, index="downloads",
                )
                hits = results.get("hits", [])
                total = results.get("total_hits", len(hits))
                self.after(0, lambda: self._on_search_done(hits, total, seq))
            except Exception as exc:
                logger.error("Failed to load popular mods: %s", exc)
                self.after(0, lambda: seq == self._search_seq and self._show_retry_ui())

        threading.Thread(target=_do_load, daemon=True).start()

    # kind -> (text color, icon name)
    _STATUS_STYLES = {
        "success": (AppConfig.COLOR_STATUS_ONLINE, "check"),
        "error": (AppConfig.COLOR_STATUS_ERROR, "close"),
        "warning": (AppConfig.COLOR_STATUS_STARTING, "warning"),
    }

    # A long status line would push the pagination controls out of the bar;
    # show a shortened line and keep the full text in the tooltip.
    _STATUS_MAX_CHARS = 64

    def _set_status(self, text: str, busy: bool = False, kind: str = None):
        """Status bar line. `kind` ("success"/"error"/"warning") tints the
        text and shows a matching icon; None is neutral progress text."""
        style = self._STATUS_STYLES.get(kind)
        color = style[0] if style else AppConfig.COLOR_TEXT_GRAY
        image = icon(style[1], 12, color) if style else None
        shown = text if len(text) <= self._STATUS_MAX_CHARS else text[:self._STATUS_MAX_CHARS - 1] + "…"
        self._status_tooltip.text = text if shown != text else ""
        if self.lbl_status.winfo_exists():
            self.lbl_status.configure(text=f" {shown}" if image else shown, text_color=color,
                                      image=image, compound="left" if image else "center")
        if self.progress_status.winfo_exists():
            if busy:
                self.progress_status.pack(side="left", padx=(0, 8), pady=6, after=self.lbl_status)
                self.progress_status.start()
            else:
                self.progress_status.stop()
                self.progress_status.pack_forget()

    def _on_toggle_hit_selection(self, key: str, hit: dict, var, card=None):
        selected = var.get()
        if selected:
            self._selected_hits[key] = hit
        else:
            self._selected_hits.pop(key, None)
        if card is not None:
            card.configure(
                border_width=2 if selected else 0,
                border_color=AppConfig.COLOR_MODRINTH_BRAND,
            )
        self._update_install_selected_bar()

    def _update_install_selected_bar(self):
        n = len(self._selected_hits)
        if hasattr(self, "btn_install_selected"):
            self.btn_install_selected.configure(
                text=f"Install Selected ({n})", state="normal" if n else "disabled",
                fg_color=AppConfig.COLOR_MODRINTH_BRAND if n else AppConfig.COLOR_BTN_GHOST,
                text_color=AppConfig.COLOR_TEXT_ON_BRIGHT if n else AppConfig.COLOR_TEXT_PRIMARY)

    def _on_install_selected(self):
        hits = list(self._selected_hits.values())
        if not hits:
            return
        ctx = self._resolve_install_context()
        if not ctx:
            return

        if len(hits) > 1 and not ZBBDialog.confirm(
            self.winfo_toplevel(), "Confirm Install",
            f"Install {len(hits)} mods/modpacks?", confirm_text="Install"
        ):
            return

        self._selected_hits.clear()
        self._update_install_selected_bar()
        self._set_status(f"Queuing {len(hits)} install(s)…")

        batch = {"done": 0, "failed": 0, "total": len(hits)}
        for hit in hits:
            if hit.get("project_type") == "modpack":
                self._on_install_modpack(hit, batch=batch)
            else:
                self._on_install(hit, batch=batch)

    def _note_batch_result(self, batch: dict, ok: bool):
        if batch is None:
            return
        batch["done"] += 1
        if not ok:
            batch["failed"] += 1
        total, done = batch["total"], batch["done"]
        if done >= total:
            failed = batch["failed"]
            if failed:
                self._set_status(f"Installed {total - failed}/{total} ({failed} failed)", kind="error")
                Toast.show(self.winfo_toplevel(),
                           f"Installed {total - failed}/{total} mods ({failed} failed)",
                           toast_type="warning")
            else:
                self._set_status(f"Installed {total}/{total}", kind="success")
                if total > 1:
                    Toast.show(self.winfo_toplevel(), f"Installed {total} mods",
                               toast_type="success")
            self._refresh_installed_state()
        else:
            self._set_status(f"Installing… {done}/{total}", busy=True)

    # ------------------------------------------------------------------
    # Render results
    # ------------------------------------------------------------------
    def _render_results(self):
        if self._view != "search":
            # Async search response landed while the Installed view is open —
            # keep the hits (rendered on toggle back) but don't clobber the UI.
            return
        self._render_gen += 1
        gen = self._render_gen

        if not self._current_hits:
            self._results_stale = False
            self._show_placeholder("No results found.\nTry a different search term.")
            return

        # Cards are built under the overlay; it lifts once they are drawn.
        self._show_loading("Loading mods")
        self._desc_labels.clear()
        self._cards = []
        for w in self.results_frame.winfo_children():
            w.destroy()
        self.results_frame._parent_canvas.yview_moveto(0)

        ctx = self._resolve_server_context()
        self._installed_slugs_cache = (
            mod_install_tracker.get_installed_slugs(ctx[0]) if ctx else set()
        )
        self._render_cards_batch(list(enumerate(self._current_hits)), gen)

    def _render_cards_batch(self, remaining: list, gen: int):
        if gen != self._render_gen or not self.winfo_exists():
            return
        chunk, rest = remaining[:_RENDER_BATCH_SIZE], remaining[_RENDER_BATCH_SIZE:]
        for idx, hit in chunk:
            self._place_card(hit, idx)
        # Lay out each small batch as it lands: one big layout pass at the end
        # froze the loading spinner for most of a second.
        self.update_idletasks()
        if rest:
            self.after(1, lambda: self._render_cards_batch(rest, gen))
        else:
            self._results_stale = False
            self._update_pagination()
            self._reveal_when_drawn(gen)

    def _place_card(self, hit: dict, row: int):
        card = self._create_mod_card(hit)
        card.grid(row=row, column=0, sticky="ew", padx=6, pady=3)
        self._cards.append([card, row, hit, self._card_state(hit)])

    def _card_state(self, hit: dict) -> tuple:
        """What a card's action button depends on: installed + known update."""
        key = hit.get("slug") or hit.get("project_id", "")
        update = self._updates_by_project.get(hit.get("project_id"))
        return key in self._installed_slugs_cache, (update or {}).get("latest_version")

    def _refresh_installed_state(self):
        """Rebuild only the cards whose installed state changed (install,
        uninstall, delete) — the rest of the page stays put, no flicker."""
        self._refresh_installed_counter()
        self._refresh_card_states()

    def _refresh_card_states(self):
        if self._view != "search" or self._results_stale:
            return
        for entry in list(self._cards):
            card, row, hit, state = entry
            if self._card_state(hit) == state or not card.winfo_exists():
                continue
            self._cards.remove(entry)
            self._place_card(hit, row)  # new card covers the old one before it goes
            card.destroy()

    def _create_mod_card(self, hit: dict) -> ctk.CTkFrame:
        title = hit.get("title", "Unknown")
        initial = title[0].upper() if title else "?"
        icon_url = hit.get("icon_url", "")
        color = AppConfig.ICON_PLACEHOLDER_COLORS[int(hashlib.md5(title.encode()).hexdigest(), 16) % len(AppConfig.ICON_PLACEHOLDER_COLORS)]

        hit_key = hit.get("slug") or hit.get("project_id", "")
        is_selected = hit_key in self._selected_hits

        card = ctk.CTkFrame(
            self.results_frame,
            corner_radius=AppConfig.RADIUS_CARD,
            fg_color=(AppConfig.COLOR_BG_CARD_LIGHT, AppConfig.COLOR_BG_CARD_DARK),
            border_width=2 if is_selected else 0,
            border_color=AppConfig.COLOR_MODRINTH_BRAND,
        )
        card.grid_columnconfigure(2, weight=1)
        card.grid_rowconfigure(0, weight=1)
        card.grid_rowconfigure(1, weight=1)

        client_only = hit.get("server_side") == "unsupported" and hit.get("project_type") != "modpack"
        select_var = ctk.BooleanVar(value=is_selected)
        chk = ctk.CTkCheckBox(
            card, text="", width=24, height=24,
            checkbox_width=20, checkbox_height=20,
            corner_radius=AppConfig.RADIUS_BADGE, border_width=2,
            fg_color=AppConfig.COLOR_MODRINTH_BRAND, hover_color=AppConfig.COLOR_MODRINTH_BRAND_HOVER,
            border_color=(AppConfig.COLOR_BORDER_LIGHT, AppConfig.COLOR_BORDER_DARK),
            variable=select_var,
            state="disabled" if client_only else "normal",
            command=lambda h=hit, k=hit_key, v=select_var, c=card: self._on_toggle_hit_selection(k, h, v, c),
        )
        chk.grid(row=0, column=0, rowspan=2, padx=(12, 4), pady=12, sticky="ns")

        icon_frame = ctk.CTkFrame(card, width=48, height=48, corner_radius=AppConfig.RADIUS_CARD, fg_color=color)
        icon_frame.grid(row=0, column=1, rowspan=2, padx=(0, 8), pady=12)
        icon_frame.grid_propagate(False)
        lbl_initial = ctk.CTkLabel(icon_frame, text=initial, font=AppConfig.FONT_TITLE,
                                   text_color=AppConfig.COLOR_TEXT_ON_ACCENT)
        lbl_initial.place(relx=0.5, rely=0.5, anchor="center")

        if icon_url:
            # Disk-cached icons apply synchronously: no letter-then-icon pop.
            cached = _ICON_CACHE.get(icon_url) or self._icon_from_disk(icon_url)
            if cached:
                self._apply_icon(icon_frame, lbl_initial, cached)
            else:
                self._queue_icon_fetch(icon_url, icon_frame, lbl_initial)

        # Info section
        info_frame = ctk.CTkFrame(card, fg_color="transparent")
        info_frame.grid(row=0, column=2, sticky="ew", padx=(0, 8), pady=(10, 0))
        info_frame.grid_columnconfigure(0, weight=1)

        author = hit.get("author", "Unknown")
        title_row = ctk.CTkFrame(info_frame, fg_color="transparent")
        title_row.grid(row=0, column=0, sticky="ew")
        lbl_title = ctk.CTkLabel(
            title_row, text=title,
            font=AppConfig.FONT_HEADING_SMALL, anchor="w",
        )
        lbl_title.pack(side="left")
        ctk.CTkLabel(
            title_row, text=f"by {author}",
            font=AppConfig.FONT_BODY_SMALL, text_color=AppConfig.COLOR_TEXT_GRAY,
            anchor="w",
        ).pack(side="left", padx=(8, 0))

        full_desc = hit.get("description", "")
        desc = self._clamp_description(full_desc, self._desc_wraplength)
        lbl_desc = ctk.CTkLabel(info_frame, text=desc,
                                text_color=AppConfig.COLOR_TEXT_GRAY,
                                font=AppConfig.FONT_BODY_SMALL,
                                anchor="w", wraplength=self._desc_wraplength, justify="left")
        lbl_desc.grid(row=1, column=0, sticky="ew", pady=(2, 0))
        lbl_desc.full_text = full_desc
        self._desc_labels.append(lbl_desc)

        # Badges row
        badge_frame = ctk.CTkFrame(card, fg_color="transparent")
        badge_frame.grid(row=1, column=2, sticky="ew", padx=(0, 8), pady=(2, 10))

        downloads = hit.get("downloads", 0)
        dl_text = self._format_downloads(downloads)
        lbl_dl = ctk.CTkLabel(badge_frame, text=dl_text,
                              image=icon("download", 11, AppConfig.COLOR_TEXT_GRAY),
                              compound="left", padx=3,
                              text_color=AppConfig.COLOR_TEXT_GRAY,
                              font=AppConfig.FONT_BODY_SMALL)
        lbl_dl.pack(side="left", padx=(0, 10))

        # Most important first: on narrow cards the row clips from the right,
        # so categories are what gets cut -- never the client/server badge.

        server_side = hit.get("server_side", "unknown")
        if client_only:
            self._pill(badge_frame, "Client-only", AppConfig.COLOR_BADGE_DANGER_BG, AppConfig.COLOR_BADGE_DANGER_TEXT)
        elif server_side == "required":
            self._pill(badge_frame, "Server", AppConfig.COLOR_BADGE_BG, AppConfig.COLOR_BADGE_TEXT)
        elif server_side == "optional":
            self._pill(badge_frame, "Client + Server", AppConfig.COLOR_BADGE_NEUTRAL_BG, AppConfig.COLOR_BADGE_NEUTRAL_TEXT)

        # Categories are decoration: neutral pills, so the colored compatibility
        # badge is the one that stands out (lime-on-green categories were low
        # contrast in dark mode, too).
        for cat in hit.get("categories", [])[:3]:
            self._pill(badge_frame, cat, AppConfig.COLOR_BADGE_NEUTRAL_BG, AppConfig.COLOR_BADGE_NEUTRAL_TEXT)

        is_modpack = hit.get("project_type") == "modpack"
        install_cmd = self._on_install_modpack if is_modpack else self._on_install
        unsupported = server_side == "unsupported" and not is_modpack
        already_installed = hit_key in self._installed_slugs_cache and not is_modpack
        if already_installed:
            update = self._updates_by_project.get(hit.get("project_id"))
            btn_install = ctk.CTkButton(
                card, text="Installed", width=100, height=32, compound="right",
                image=icon("dot", 10, AppConfig.COLOR_ACCENT_AMBER) if update else icon(
                    "chevron_down", 12, AppConfig.COLOR_MODRINTH_TEXT),
                corner_radius=AppConfig.RADIUS_BTN,
                fg_color=AppConfig.COLOR_BADGE_BG, hover_color=AppConfig.COLOR_BTN_GHOST_HOVER,
                text_color=AppConfig.COLOR_MODRINTH_TEXT, font=AppConfig.FONT_LABEL_SMALL,
            )
            btn_install.configure(command=lambda b=btn_install, h=hit, u=update: self._open_installed_menu(b, h, u))
            ToolTip(btn_install, f"Update available: {update.get('latest_version', '?')}" if update
                    else "Installed on this server")
        else:
            btn_install = ctk.CTkButton(
                card, text="Client-only" if unsupported else "Install", width=90, height=32,
                corner_radius=AppConfig.RADIUS_BTN,
                fg_color="transparent", border_width=AppConfig.BORDER_BTN,
                border_color=(AppConfig.COLOR_BORDER_LIGHT, AppConfig.COLOR_BORDER_DARK) if unsupported else AppConfig.COLOR_MODRINTH_BRAND,
                hover_color=AppConfig.COLOR_BTN_GHOST_HOVER if unsupported else AppConfig.COLOR_BADGE_BG,
                text_color=AppConfig.COLOR_TEXT_MUTED if unsupported else AppConfig.COLOR_MODRINTH_TEXT,
                font=AppConfig.FONT_LABEL_SMALL,
                state="disabled" if unsupported else "normal",
                command=None if unsupported else lambda h=hit, fn=install_cmd: fn(h),
            )
        btn_install.grid(row=0, column=3, rowspan=2, padx=(4, 12), pady=12, sticky="e")

        return card

    def _open_installed_menu(self, button, hit: dict, update: Optional[dict]):
        """Actions for an installed mod: update (when one is known) and uninstall."""
        key = hit.get("slug") or hit.get("project_id", "")
        title = hit.get("title", key)
        menu = themed_menu(self)
        if update:
            menu.add_command(label=f"Update to {update.get('latest_version', 'latest')}",
                             command=lambda: self._update_from_card(update), icon_name="download")
            menu.add_separator()
        add_danger_command(menu, "Uninstall", lambda: self._confirm_uninstall_mod(key, title), icon_name="trash")
        try:
            menu.tk_popup(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height())
        finally:
            menu.grab_release()

    def _update_from_card(self, update: dict):
        ctx = self._resolve_server_context()
        if not ctx:
            return
        if self._server_is_running():
            self._warn_server_running()
            return
        fname = update.get("filename", "")
        fpath = next((f for f in self._installed_jar_files(ctx[0]) if os.path.basename(f) == fname), None)
        if fpath:
            self._apply_single_update(fpath, update)

    @staticmethod
    def _pill(parent, text: str, fg_color, text_color) -> None:
        ctk.CTkLabel(
            parent, text=text, font=AppConfig.FONT_MICRO,
            text_color=text_color, fg_color=fg_color,
            corner_radius=AppConfig.RADIUS_BADGE, padx=8, pady=2,
        ).pack(side="left", padx=(0, 4))

    # ------------------------------------------------------------------
    # Installed view toggle (M.6)
    # ------------------------------------------------------------------
    def _toggle_installed_view(self):
        if self._view == "search":
            self._view = "installed"
            self.btn_installed.configure(
                fg_color=AppConfig.COLOR_BTN_PRIMARY, hover_color=AppConfig.COLOR_BTN_PRIMARY_HOVER,
                text="Explore", text_color=AppConfig.COLOR_TEXT_ON_ACCENT, image=None,
            )
            self._installed_tooltip.text = ""
            self._hide_loading()
            self._pagination_controls.pack_forget()
            self.btn_install_selected.pack_forget()
            self._btn_select_all.pack(side="left", padx=(8, 0), pady=6, before=self.lbl_status)
            self._installed_actions.pack(side="right", padx=8, pady=6)
            self._set_status("")
            # Built beneath the search list; raised once drawn.
            self._render_installed(behind=True)
        else:
            self._view = "search"
            self.btn_installed.configure(
                fg_color=AppConfig.COLOR_BTN_GHOST, hover_color=AppConfig.COLOR_BTN_GHOST_HOVER,
                text_color=AppConfig.COLOR_TEXT_PRIMARY,
            )
            self._update_installed_button()
            self._render_gen += 1  # abandon an in-flight Installed render
            self._hide_loading()
            self._btn_select_all.pack_forget()
            self._installed_actions.pack_forget()
            self.btn_install_selected.pack(side="right", padx=8, pady=6)
            self._set_status("")
            self._raise_list(self.results_frame)
            if self._search_context_dirty:
                self._reload_search()
            elif self._results_stale:
                self._render_results()
            else:
                self._update_pagination()
                # Cards stayed alive underneath; only files deleted from the
                # Installed view can have changed their state.
                ctx = self._resolve_server_context()
                self._installed_slugs_cache = (
                    mod_install_tracker.get_installed_slugs(ctx[0]) if ctx else set()
                )
                self._refresh_installed_state()

    @staticmethod
    def _installed_jar_files(server_name: str) -> list:
        files = []
        for d in (os.path.join(SERVERS_DIR, server_name, "mods"), os.path.join(SERVERS_DIR, server_name, "plugins")):
            if os.path.isdir(d):
                files.extend(os.path.join(d, f) for f in sorted(os.listdir(d)) if f.endswith(".jar"))
        return files

    def _refresh_installed_counter(self, check_updates: bool = False):
        """Installed (N) on the toggle button, plus an amber dot when the
        background check found updates. check_updates hits Modrinth, so it
        only runs when the target server changes."""
        ctx = self._resolve_server_context()
        self._installed_count = len(self._installed_jar_files(ctx[0])) if ctx else 0
        self._update_installed_button()
        if not (check_updates and ctx and ctx[2] and self._installed_count):
            return
        key = ctx

        def _worker():
            try:
                updates = self.client.check_updates(ctx[0], ctx[1], ctx[2])
            except Exception as exc:
                logger.debug("Background update count failed: %s", exc)
                return

            def _apply():
                if self.winfo_exists() and self._context_key == key:
                    self._update_count = len(updates)
                    self._updates_by_project = {u["project_id"]: u for u in updates if u.get("project_id")}
                    self._update_installed_button()
                    self._refresh_card_states()
            self.after(0, _apply)

        threading.Thread(target=_worker, daemon=True).start()

    def _update_installed_button(self):
        if self.on_installed_count:
            self.on_installed_count(self._installed_count)
        if self._view != "search":
            return
        n, updates = self._installed_count, self._update_count
        self.btn_installed.configure(
            text=f"Installed ({n})" if self._context_key else "Installed",
            image=icon("dot", 10, AppConfig.COLOR_ACCENT_AMBER) if updates else None,
        )
        self._installed_tooltip.text = (
            f"{updates} update{'s' if updates != 1 else ''} available" if updates else "")

    def _render_installed(self, behind: bool = False):
        """(Re)build the Installed list.

        behind=True builds it under the still-visible search list and raises
        it when done; otherwise (refresh after delete/update) the list is
        covered while it rebuilds.
        """
        self._render_gen += 1
        gen = self._render_gen
        self._selected_files.clear()
        self._installed_files = []
        self._update_installed_action_bar()
        if not behind:
            self._show_loading("Loading installed mods", delay_spinner=True)
        for w in self.installed_frame.winfo_children():
            w.destroy()
        self.installed_frame._parent_canvas.yview_moveto(0)

        ctx = self._resolve_server_context()
        files = self._installed_jar_files(ctx[0]) if ctx else []
        self._installed_files = files
        self._installed_count = len(files)
        has_files = bool(files)
        self._btn_select_all.configure(state="normal" if has_files else "disabled")
        self._btn_check_updates.configure(state="normal" if has_files else "disabled")

        if not ctx:
            ctk.CTkLabel(
                self.installed_frame, text="Select a server to view installed mods.",
                text_color=AppConfig.COLOR_TEXT_NOTE, font=AppConfig.FONT_BODY, justify="center",
            ).grid(row=0, column=0, pady=60, padx=20)
            self._reveal_when_drawn(gen, self.installed_frame)
            return

        count = len(files)
        self._set_status(f"{count} file{'s' if count != 1 else ''} installed on {ctx[0]}")

        if not files:
            ctk.CTkLabel(
                self.installed_frame, text="", image=icon("package", 36, AppConfig.COLOR_TEXT_MUTED),
            ).grid(row=1, column=0, pady=(24, 4))
            ctk.CTkLabel(
                self.installed_frame,
                text="No mods or plugins installed.",
                font=AppConfig.FONT_BODY, text_color=AppConfig.COLOR_TEXT_NOTE,
            ).grid(row=2, column=0, pady=(0, 10))
            ctk.CTkButton(
                self.installed_frame, text="Browse Popular Mods",
                command=self._toggle_installed_view,
                fg_color=AppConfig.COLOR_BTN_PRIMARY,
                hover_color=AppConfig.COLOR_BTN_PRIMARY_HOVER,
                text_color=AppConfig.COLOR_TEXT_ON_ACCENT, font=AppConfig.FONT_LABEL_SMALL,
                corner_radius=AppConfig.RADIUS_BTN, height=32,
            ).grid(row=3, column=0, pady=(0, 24))
            self._reveal_when_drawn(gen, self.installed_frame)
            return

        self._installed_checkboxes = {}
        self._installed_row_frames = {}
        self._render_installed_rows(list(enumerate(files)), gen)
        self._check_updates_for_badges(ctx[0], ctx[1], ctx[2], gen)

    def _check_updates_for_badges(self, server_name: str, mc_version: str, loader: str, gen: int):
        def _worker():
            try:
                updates = self.client.check_updates(server_name, mc_version, loader)
            except Exception as exc:
                logger.debug("Background update check failed: %s", exc)
                return
            if gen != self._render_gen or not self.winfo_exists():
                return
            self._pending_updates = {u["filename"]: u for u in updates}
            self._update_count = len(updates)
            self.after(0, lambda: self._apply_update_badges(gen))

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_update_badges(self, gen: int):
        if gen != self._render_gen or not self.winfo_exists():
            return
        for fpath, row_frame in self._installed_row_frames.items():
            fname = os.path.basename(fpath)
            update = self._pending_updates.get(fname)
            if update:
                self._add_update_badge(row_frame, fpath, update)

    def _add_update_badge(self, row_frame, fpath: str, update: dict):
        badge = ctk.CTkButton(
            row_frame, text=f"● Update {update.get('latest_version', '')}".strip(),
            width=0, height=22, corner_radius=AppConfig.RADIUS_BADGE,
            fg_color=AppConfig.COLOR_BTN_WARNING, hover_color=AppConfig.COLOR_BTN_WARNING_HOVER,
            text_color=AppConfig.COLOR_TEXT_ON_ACCENT, font=AppConfig.FONT_MICRO_BOLD,
            command=lambda: self._apply_single_update(fpath, update, badge),
        )
        badge.grid(row=0, column=2, sticky="e", padx=4)
        ToolTip(badge, f"Update available: {update.get('latest_version', '?')}")

    def _apply_single_update(self, fpath: str, update: dict, badge=None):
        ctx = self._resolve_server_context()
        if not ctx:
            return
        server_name, _mc_version, loader = ctx
        fname = os.path.basename(fpath)
        if badge is not None:
            badge.configure(state="disabled", text="Updating…")
        self._set_status(f"Creating snapshot before updating {fname}…", busy=True)

        def _apply(u):
            self.after(0, lambda: self._set_status(f"Updating {fname}…", busy=True))
            return self.client.apply_update(u, server_name, loader)

        def _worker():
            error, updated, _failed = _snapshot_then_apply(
                self.create_snapshot, server_name, [update], _apply)
            if error:
                # Nothing was touched — leave _pending_updates intact so the
                # badge still reflects a real, retryable update offer.
                self.after(0, lambda: self._set_status(f"Update of {fname} aborted — {error}", kind="error"))
                if badge is not None:
                    self.after(0, lambda: badge.configure(
                        state="normal", text=f"● Update {update.get('latest_version', '')}".strip()))
                return

            self._pending_updates.pop(fname, None)
            if updated:
                self.after(0, lambda: self._set_status(f"Updated {fname} — snapshot saved (rollback in Backups tab)", kind="success"))
            else:
                self.after(0, lambda: self._set_status(f"Update failed for {fname} — restore snapshot from Backups tab", kind="error"))
            self.after(0, self._after_update_applied)

        threading.Thread(target=_worker, daemon=True).start()

    def _after_update_applied(self):
        if self._view == "installed":
            self._render_installed()
        else:
            self._refresh_installed_counter(check_updates=True)

    def _render_installed_rows(self, remaining: list, gen: int):
        if gen != self._render_gen or not self.winfo_exists():
            return
        chunk, rest = remaining[:15], remaining[15:]
        for i, fpath in chunk:
            fname = os.path.basename(fpath)
            row_frame = ctk.CTkFrame(self.installed_frame, corner_radius=AppConfig.RADIUS_BTN,
                                     fg_color=(AppConfig.COLOR_BG_CARD_LIGHT, AppConfig.COLOR_BG_CARD_DARK),
                                     border_width=1,
                                     border_color=(AppConfig.COLOR_BORDER_LIGHT, AppConfig.COLOR_BORDER_DARK))
            row_frame.grid(row=i, column=0, sticky="ew", padx=6, pady=3)
            row_frame.grid_columnconfigure(1, weight=1)

            var = ctk.BooleanVar(value=fpath in self._selected_files)
            chk = ctk.CTkCheckBox(
                row_frame, text="", width=24, height=24,
                checkbox_width=20, checkbox_height=20,
                corner_radius=AppConfig.RADIUS_BADGE, border_width=2,
                fg_color=AppConfig.COLOR_MODRINTH_BRAND, hover_color=AppConfig.COLOR_MODRINTH_BRAND_HOVER,
                border_color=(AppConfig.COLOR_BORDER_LIGHT, AppConfig.COLOR_BORDER_DARK),
                variable=var,
                command=lambda fp=fpath, v=var: self._on_toggle_installed_selection(fp, v),
            )
            chk.grid(row=0, column=0, padx=(12, 4), pady=8)
            self._installed_checkboxes[fpath] = var

            ctk.CTkLabel(row_frame, text=fname, font=AppConfig.FONT_CAPTION, anchor="w").grid(
                row=0, column=1, sticky="w", padx=4, pady=8)

            btn_del = ctk.CTkButton(
                row_frame, text="Delete", width=64, height=28,
                corner_radius=AppConfig.RADIUS_BTN,
                fg_color=AppConfig.COLOR_BTN_DANGER, hover_color=AppConfig.COLOR_BTN_DANGER_HOVER,
                text_color=AppConfig.COLOR_TEXT_ON_ACCENT, font=AppConfig.FONT_BADGE,
                command=lambda fp=fpath: self._confirm_delete_mod(fp),
            )
            btn_del.grid(row=0, column=3, padx=(4, 12), pady=8)
            self._installed_row_frames[fpath] = row_frame
        if rest:
            self.after(1, lambda: self._render_installed_rows(rest, gen))
        else:
            self._reveal_when_drawn(gen, self.installed_frame)

    def _on_toggle_installed_selection(self, filepath: str, var):
        if var.get():
            self._selected_files.add(filepath)
        else:
            self._selected_files.discard(filepath)
        self._update_installed_action_bar()

    def _select_all_installed(self, files: list):
        all_selected = len(self._selected_files) == len(files)
        for fpath in files:
            if all_selected:
                self._selected_files.discard(fpath)
            else:
                self._selected_files.add(fpath)
            var = self._installed_checkboxes.get(fpath)
            if var is not None:
                var.set(fpath in self._selected_files)
        self._update_installed_action_bar()

    def _update_installed_action_bar(self):
        n = len(self._selected_files)
        _ghost = AppConfig.COLOR_BTN_GHOST
        if hasattr(self, "_btn_delete_selected"):
            self._btn_delete_selected.configure(
                text=f"Delete ({n})", state="normal" if n else "disabled",
                fg_color=AppConfig.COLOR_BTN_DANGER if n else _ghost,
                text_color=AppConfig.COLOR_TEXT_ON_ACCENT if n else AppConfig.COLOR_TEXT_PRIMARY)
        if hasattr(self, "_btn_update_selected"):
            self._btn_update_selected.configure(
                text=f"Update ({n})", state="normal" if n else "disabled",
                fg_color=AppConfig.COLOR_MODRINTH_BRAND if n else _ghost,
                text_color=AppConfig.COLOR_TEXT_ON_BRIGHT if n else AppConfig.COLOR_TEXT_PRIMARY)

    def _confirm_uninstall_mod(self, slug: str, title: str):
        ctx = self._resolve_server_context()
        if not ctx:
            return
        if self._server_is_running():
            self._warn_server_running()
            return
        server_name = ctx[0]
        fname = mod_install_tracker.get_installed_filename(server_name, slug)
        if not fname:
            return
        filepath = None
        for subdir in ("mods", "plugins"):
            candidate = os.path.join(SERVERS_DIR, server_name, subdir, fname)
            if os.path.isfile(candidate):
                filepath = candidate
                break
        if not ZBBDialog.confirm(self.winfo_toplevel(), "Uninstall Mod",
                                  f"Uninstall '{title}'?", confirm_text="Uninstall", danger=True):
            return
        try:
            if filepath:
                os.remove(filepath)
            mod_install_tracker.remove_install(server_name, slug)
            self._set_status(f"Uninstalled {title}", kind="success")
            self._installed_slugs_cache.discard(slug)
            self._refresh_installed_state()
        except OSError as exc:
            self._set_status(f"Failed to uninstall {title}: {exc}", kind="error")

    def _confirm_delete_mod(self, filepath: str):
        if self._server_is_running():
            self._warn_server_running()
            return
        fname = os.path.basename(filepath)
        if not ZBBDialog.confirm(self.winfo_toplevel(), "Delete Mod",
                                 f"Delete '{fname}'?", confirm_text="Delete", danger=True):
            return
        try:
            os.remove(filepath)
            # Untrack it as well (the bulk delete already did): a mod still
            # listed in installed_mods.json keeps showing as "Installed" and
            # is skipped when another mod needs it as a dependency.
            ctx = self._resolve_server_context()
            if ctx:
                server_name = ctx[0]
                slug = next((s for s in mod_install_tracker.get_installed_slugs(server_name)
                             if mod_install_tracker.get_installed_filename(server_name, s) == fname), None)
                mod_install_tracker.remove_install_by_filename(server_name, fname)
                if slug:
                    self._installed_slugs_cache.discard(slug)
            self._set_status(f"Deleted {fname}", kind="success")
            self._render_installed()  # refresh inline
        except OSError as exc:
            self._set_status(f"Failed to delete {fname}: {exc}", kind="error")

    def _on_delete_selected(self):
        selected = list(self._selected_files)
        if not selected:
            return
        if self._server_is_running():
            self._warn_server_running()
            return
        if not ZBBDialog.confirm(
            self.winfo_toplevel(), "Delete Selected Mods",
            f"Delete {len(selected)} selected file(s)?", confirm_text="Delete", danger=True
        ):
            return

        ctx = self._resolve_server_context()
        server_name = ctx[0] if ctx else None
        filename_to_slug = {}
        if server_name:
            for slug in mod_install_tracker.get_installed_slugs(server_name):
                filename_to_slug[mod_install_tracker.get_installed_filename(server_name, slug)] = slug

        deleted, failed = 0, 0
        for fpath in selected:
            try:
                fname = os.path.basename(fpath)
                os.remove(fpath)
                if server_name:
                    mod_install_tracker.remove_install_by_filename(server_name, fname)
                    slug = filename_to_slug.get(fname)
                    if slug:
                        self._installed_slugs_cache.discard(slug)
                deleted += 1
            except OSError as exc:
                logger.warning("Failed to delete %s: %s", fpath, exc)
                failed += 1

        self._set_status(f"Deleted {deleted} file(s)" + (f", {failed} failed" if failed else ""), kind="success")
        self._render_installed()

    def _on_update_selected(self):
        ctx = self._resolve_server_context()
        if not ctx:
            return
        server_name, mc_version, loader = ctx
        selected_filenames = {os.path.basename(fp) for fp in self._selected_files}
        if not selected_filenames:
            return

        self._set_status("Checking for updates…", busy=True)

        def _worker():
            try:
                updates = self.client.check_updates(server_name, mc_version, loader)
            except Exception as exc:
                self.after(0, lambda e=exc: self._set_status(f"Update check failed: {e}", kind="error"))
                return

            matched = _filter_updates_for_selection(updates, selected_filenames)
            if not matched:
                self.after(0, lambda: self._set_status("No updates available for the selected mods."))
                return

            def _apply(u):
                self.after(0, lambda: self._set_status(f"Updating {u['filename']}…"))
                return self.client.apply_update(u, server_name, loader)

            self.after(0, lambda: self._set_status("Creating snapshot before updating…", busy=True))
            error, updated, failed = _snapshot_then_apply(self.create_snapshot, server_name, matched, _apply)
            if error:
                self.after(0, lambda: self._set_status(f"Updates aborted — {error}", kind="error"))
                return

            self.after(0, lambda: self._set_status(
                f"Updated {updated} mod(s)" + (f", {failed} failed" if failed else "")
                + " — snapshot saved (rollback in Backups tab)", kind="success"))
            self.after(0, self._render_installed)

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Install action
    # ------------------------------------------------------------------
    def _on_install(self, hit: dict, batch: dict = None):
        ctx = self._resolve_install_context()
        if not ctx:
            self._note_batch_result(batch, ok=False)
            return
        server_name, mc_version, loader = ctx

        slug = hit.get("slug", hit.get("project_id", ""))
        title = hit.get("title", slug)
        self._set_status(f"Loading versions for {title}…", busy=True)

        def _fetch_versions():
            try:
                versions = self.client.get_versions(slug, mc_version=mc_version, loader=loader)
                if not versions:
                    self.after(0, lambda: self._set_status(f"No compatible versions of {title} found.", kind="error"))
                    self.after(0, lambda: self._note_batch_result(batch, ok=False))
                    return
                if len(versions) == 1:
                    self._do_install_version(versions[0], server_name, loader, title, slug,
                                              batch=batch, mc_version=mc_version)
                else:
                    self.after(0, lambda: self._show_version_picker(
                        versions, title,
                        on_confirm=lambda v: self._do_install_version(
                            v, server_name, loader, title, slug, batch=batch, mc_version=mc_version),
                        on_cancel=lambda: self._on_version_pick_cancelled(title, batch),
                    ))
            except Exception as exc:
                logger.debug("Project fetch error: %s", exc)
                self.after(0, lambda e=exc: self._set_status(f"Failed to load versions: {e}", kind="error"))
                self.after(0, lambda: self._note_batch_result(batch, ok=False))

        threading.Thread(target=_fetch_versions, daemon=True).start()

    def _do_install_version(self, version, server_name, loader, title, slug,
                             batch: dict = None, mc_version: str = None):
        self._set_status(f"Installing {title}…", busy=True)

        def _install_one(version, server_name, loader, title, slug) -> bool:
            """Download+record a single mod version. Returns True on success."""
            path = self.client.download_version(
                version, server_name, loader,
                progress_callback=lambda p: self.after(
                    0, lambda: self._set_status(f"Downloading {title}… {int(p * 100)}%")
                ),
            )
            if not path:
                return False
            fname = os.path.basename(path)
            mod_install_tracker.record_install(server_name, slug, fname)

            def _mark_installed(slug=slug, fname=fname):
                self._installed_slugs_cache.add(slug)

            self.after(0, _mark_installed)
            logger.info("Installed %s to %s", title, path)
            return True

        def _install():
            try:
                ok = _install_one(version, server_name, loader, title, slug)
                if not ok:
                    self.after(0, lambda: self._set_status(f"Install failed for {title}.", kind="error"))
                    self.after(0, lambda: self._note_batch_result(batch, ok=False))
                    return

                self.after(0, lambda: self._set_status(f"Installed {title}", kind="success"))

                if mc_version:
                    self._resolve_and_install_dependencies(
                        version, server_name, loader, mc_version, title)

                if batch is None:
                    self.after(0, self._refresh_installed_state)
                self.after(0, lambda: self._note_batch_result(batch, ok=True))
            except Exception as exc:
                self.after(0, lambda e=exc: self._set_status(f"Install failed: {e}", kind="error"))
                self.after(0, lambda: self._note_batch_result(batch, ok=False))

        threading.Thread(target=_install, daemon=True).start()

    def _resolve_and_install_dependencies(self, version, server_name, loader, mc_version, title):
        """Resolve required deps of *version* and install them after a single
        confirm. Runs on a background thread; blocks on the confirm dialog
        via an Event so the primary install's batch/status bookkeeping
        happens after dependency handling completes."""
        try:
            dep_result = self.client.get_required_dependencies(
                version, mc_version, loader, self._installed_slugs_cache)
        except Exception as exc:
            logger.debug("Dependency resolution failed for %s: %s", title, exc)
            return
        deps = dep_result.get("required", [])
        incompatible = dep_result.get("incompatible", [])

        conflicting = [
            d["project"] for d in incompatible
            if d["project"].get("slug") in self._installed_slugs_cache
        ]

        if not deps and not conflicting:
            return

        message = ""
        if deps:
            names = ", ".join(d["project"].get("title", d["project"].get("slug", "?")) for d in deps)
            message += f"{title} requires: {names}.\n\nInstall these dependencies too?"
        if conflicting:
            conflict_names = ", ".join(p.get("title", p.get("slug", "?")) for p in conflicting)
            warning = f"Warning: {title} conflicts with installed: {conflict_names}"
            message = f"{message}\n\n{warning}" if message else warning

        if not deps:
            self.after(0, lambda: self._set_status(
                f"{title} conflicts with installed mod(s): "
                + ", ".join(p.get("title", p.get("slug", "?")) for p in conflicting), kind="warning"
            ))
            return

        confirmed = threading.Event()
        answer = {}

        def _ask():
            answer["ok"] = ZBBDialog.confirm(
                self.winfo_toplevel(), "Install Required Dependencies", message,
            )
            confirmed.set()

        self.after(0, _ask)
        confirmed.wait()
        if not answer.get("ok"):
            return

        for dep in deps:
            dep_project = dep["project"]
            dep_version = dep["version"]
            dep_slug = dep_project.get("slug", dep_project.get("id", ""))
            dep_title = dep_project.get("title", dep_slug)
            try:
                dep_path = self.client.download_version(
                    dep_version, server_name, loader,
                    progress_callback=lambda p, t=dep_title: self.after(
                        0, lambda: self._set_status(f"Downloading {t}… {int(p * 100)}%")
                    ),
                )
                if dep_path:
                    dep_fname = os.path.basename(dep_path)
                    mod_install_tracker.record_install(server_name, dep_slug, dep_fname)

                    def _mark(dep_slug=dep_slug):
                        self._installed_slugs_cache.add(dep_slug)

                    self.after(0, _mark)
                    logger.info("Installed dependency %s to %s", dep_title, dep_path)
            except Exception as exc:
                logger.warning("Failed to install dependency %s: %s", dep_title, exc)

    def _on_install_modpack(self, hit: dict, batch: dict = None):
        ctx = self._resolve_install_context()
        if not ctx:
            self._note_batch_result(batch, ok=False)
            return
        server_name, mc_version, loader = ctx

        slug = hit.get("slug", hit.get("project_id", ""))
        title = hit.get("title", slug)
        self._set_status(f"Loading versions for {title}…", busy=True)

        def _fetch_versions():
            try:
                versions = self.client.get_versions(slug, mc_version=mc_version, loader=loader)
                if not versions:
                    self.after(0, lambda: self._set_status(f"No compatible versions of {title} found.", kind="error"))
                    self.after(0, lambda: self._note_batch_result(batch, ok=False))
                    return
                if len(versions) == 1:
                    self._do_install_modpack_version(versions[0], server_name, title, batch=batch)
                else:
                    self.after(0, lambda: self._show_version_picker(
                        versions, title,
                        on_confirm=lambda v: self._do_install_modpack_version(v, server_name, title, batch=batch),
                        on_cancel=lambda: self._on_version_pick_cancelled(title, batch),
                    ))
            except Exception as exc:
                logger.debug("Modpack version fetch error: %s", exc)
                self.after(0, lambda e=exc: self._set_status(f"Failed to load versions: {e}", kind="error"))
                self.after(0, lambda: self._note_batch_result(batch, ok=False))

        threading.Thread(target=_fetch_versions, daemon=True).start()

    def _do_install_modpack_version(self, version, server_name, title, batch: dict = None):
        self._set_status(f"Installing modpack {title}…", busy=True)

        def _install():
            tmp_dir = tempfile.mkdtemp(prefix="zbb_modpack_")
            try:
                downloaded = self.client.download_version_to(
                    version, tmp_dir,
                    progress_callback=lambda p: self.after(
                        0, lambda: self._set_status(f"Downloading {title}… {int(p * 100)}%")
                    ),
                )
                if not downloaded:
                    self.after(0, lambda: self._set_status(f"Download failed for {title}.", kind="error"))
                    self.after(0, lambda: self._note_batch_result(batch, ok=False))
                    return

                meta = get_server_meta(server_name)
                summary = install_mrpack(
                    downloaded, server_name,
                    progress_callback=lambda msg: self.after(0, lambda m=msg: self._set_status(m)),
                    server_type=meta.get("type"),
                    mc_version=meta.get("version"),
                )
                self.after(0, lambda: self._set_status(
                    f"Modpack {title}: {self._format_mrpack_summary(summary)}", kind="success"))
                logger.info("Installed modpack %s to server %s", title, server_name)
                self.after(0, self._refresh_installed_state)
                self.after(0, lambda: self._note_batch_result(batch, ok=True))
            except MrpackCompatibilityError as exc:
                self.after(0, lambda e=exc: self._set_status(f"Incompatible: {e}", kind="error"))
                self.after(0, lambda e=exc: ZBBDialog.info(
                    self.winfo_toplevel(), "Incompatible Modpack", str(e), kind="warning"))
                self.after(0, lambda: self._note_batch_result(batch, ok=False))
            except Exception as exc:
                self.after(0, lambda e=exc: self._set_status(f"Modpack install failed: {e}", kind="error"))
                self.after(0, lambda: self._note_batch_result(batch, ok=False))
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        threading.Thread(target=_install, daemon=True).start()

    def _on_version_pick_cancelled(self, title, batch) -> None:
        # Without this the status bar kept spinning on "Loading versions…"
        # and a batch install never reached its "k/N done" end.
        self._set_status(f"Install of {title} cancelled.")
        self._note_batch_result(batch, ok=False)

    def _show_version_picker(self, versions, title, on_confirm, on_cancel=None):
        dialog = ZBBToplevel(self)
        dialog.title(f"Choose Version — {title}")
        dialog.geometry("460x360")
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()
        apply_rounded_corners(dialog)

        header, _, _ = dialog_header(dialog, "Choose Version", title)
        header.pack(fill="x", padx=16, pady=(14, 8))
        frame = ScrollableFrame(dialog, corner_radius=AppConfig.RADIUS_CARD)
        frame.pack(fill="both", expand=True, padx=12, pady=(0, 0))

        var = ctk.StringVar(value=versions[0].get("id", ""))

        for i, v in enumerate(versions):
            vnum = v.get("version_number", "?")
            mc_v = ", ".join(v.get("game_versions", []))
            rb = ctk.CTkRadioButton(
                frame, text=f"{vnum}  (MC: {mc_v})",
                variable=var, value=v.get("id", ""),
                font=AppConfig.FONT_CAPTION,
            )
            rb.grid(row=i + 1, column=0, sticky="w", padx=8, pady=2)

        def _on_confirm():
            selected_id = var.get()
            for v in versions:
                if v.get("id") == selected_id:
                    dialog.destroy()
                    on_confirm(v)
                    break

        def _on_cancel():
            dialog.destroy()
            if on_cancel:
                on_cancel()

        btn_frame, _, _ = dialog_buttons(
            dialog, "Install", _on_confirm, "Cancel", _on_cancel,
            primary_colors=(AppConfig.COLOR_MODRINTH_BRAND, AppConfig.COLOR_MODRINTH_BRAND_HOVER,
                            AppConfig.COLOR_TEXT_ON_BRIGHT),
            primary_width=110,
        )
        btn_frame.pack(fill="x", padx=12, pady=12)
        dialog.protocol("WM_DELETE_WINDOW", _on_cancel)

    # ------------------------------------------------------------------
    # Optimizer bundle
    # ------------------------------------------------------------------
    def _on_player_mods(self):
        ctx = self._resolve_server_context()
        if not ctx:
            self._set_status("Select a server first.", kind="warning")
            return
        server_name, mc_version, loader = ctx
        if loader not in ("fabric", "forge"):
            ZBBDialog.info(
                self.winfo_toplevel(), "Nothing to Install",
                "Players only need matching mods on Fabric and Forge servers. "
                "Plugins run on the server alone: players join this one with a plain "
                f"Minecraft {mc_version} game.",
            )
            return
        from app.ui.client_mods_dialog import ClientModsDialog
        address = self.get_join_address() if self.get_join_address else ""
        ClientModsDialog(self.winfo_toplevel(), server_name, mc_version, loader, join_address=address or "")

    def _on_install_optimizers(self):
        ctx = self._resolve_install_context()
        if not ctx:
            return
        server_name, mc_version, loader = ctx

        if loader not in ("fabric", "forge"):
            ZBBDialog.info(
                self.winfo_toplevel(), "Fabric or Forge Required",
                "The Optimizer Bundle only supports Fabric or Forge servers.",
            )
            return

        bundle = self.OPTIMIZERS_FABRIC if loader == "fabric" else self.OPTIMIZERS_FORGE

        self._set_status("Installing Optimizer Bundle...", busy=True)

        def _run_opt():
            failed = []
            for mod in bundle:
                self.after(0, lambda m=mod: self._set_status(f"Installing {m['name']}..."))
                try:
                    versions = self.client.get_versions(mod["slug"], mc_version=mc_version, loader=loader)
                    if not versions:
                        failed.append(f"{mod['name']} (no build for MC {mc_version} yet)")
                        continue
                    path = self.client.download_mod(mod["slug"], server_name, mc_version, loader)
                    if not path:
                        failed.append(mod["name"])
                    else:
                        mod_install_tracker.record_install(server_name, mod["slug"], os.path.basename(path))
                except Exception as exc:
                    logger.error("Failed to install %s: %s", mod["name"], exc)
                    failed.append(mod["name"])

            if failed:
                msg = f"Installed {len(bundle) - len(failed)}/{len(bundle)}. Failed: {', '.join(failed)}"
                self.after(0, lambda: self._set_status(msg, kind="warning"))
                self.after(0, lambda: ZBBDialog.info(
                    self.winfo_toplevel(), "Optimizer Bundle", msg, kind="warning"
                ))
            else:
                self.after(0, lambda: self._set_status("Optimizer Bundle installed.", kind="success"))
            # Installed count, tab badge and card states.
            self.after(0, self._refresh_installed_state)

        threading.Thread(target=_run_opt, daemon=True).start()

    # ------------------------------------------------------------------
    # Update checker
    # ------------------------------------------------------------------
    def _on_check_updates(self):
        ctx = self._resolve_server_context()
        if not ctx:
            self._set_status("Select a server first.", kind="warning")
            return
        server_name, mc_version, loader = ctx

        self._set_status("Checking for updates…", busy=True)

        def _check():
            # No trailing "Ready": it replaced "All mods are up to date" and
            # the error message in the same loop turn, so neither was seen.
            try:
                updates = self.client.check_updates(server_name, mc_version, loader)
                self.after(0, lambda: self._show_updates_dialog(updates))
            except Exception as exc:
                self.after(0, lambda e=exc: self._set_status(f"Update check failed: {e}", kind="error"))

        threading.Thread(target=_check, daemon=True).start()

    def _show_updates_dialog(self, updates):
        if not updates:
            self._set_status("All mods are up to date.", kind="success")
            return

        dialog = ZBBToplevel(self)
        dialog.title("Mod Updates Available")
        dialog.geometry("520x400")
        dialog.transient(self.winfo_toplevel())
        apply_rounded_corners(dialog)
        dialog.grab_set()

        count = len(updates)
        self._set_status(f"{count} update{'s' if count != 1 else ''} available.")
        header, _, _ = dialog_header(dialog, "Mod Updates", f"{count} update{'s' if count != 1 else ''} available")
        header.pack(fill="x", padx=16, pady=(14, 8))
        frame = ScrollableFrame(dialog, corner_radius=AppConfig.RADIUS_CARD)
        frame.pack(fill="both", expand=True, padx=12, pady=(0, 12))

        for i, u in enumerate(updates):
            card = ctk.CTkFrame(frame, corner_radius=AppConfig.RADIUS_CARD)
            card.grid(row=i + 1, column=0, sticky="ew", pady=3)
            card.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(card, text=u["filename"], font=AppConfig.FONT_SUBHEADING, anchor="w").grid(
                row=0, column=0, sticky="w", padx=10, pady=(8, 0))
            ctk.CTkLabel(card, text=f"→ {u.get('latest_version', 'newer version')} available",
                         font=AppConfig.FONT_BODY_SMALL, anchor="w").grid(
                row=1, column=0, sticky="w", padx=10, pady=(0, 8))

        ctk.CTkButton(dialog, text="Close", width=100, height=32,
                       corner_radius=AppConfig.RADIUS_BTN, fg_color=AppConfig.COLOR_BTN_GHOST, text_color=AppConfig.COLOR_TEXT_PRIMARY,
                       hover_color=AppConfig.COLOR_BTN_GHOST_HOVER,
                       command=dialog.destroy).pack(pady=8)

    # ------------------------------------------------------------------
    # Icon loading
    # ------------------------------------------------------------------
    def _queue_icon_fetch(self, icon_url: str, icon_frame, lbl_initial):
        with _ICONS_LOCK:
            if icon_url in _ICONS_IN_FLIGHT:
                return
            _ICONS_IN_FLIGHT.add(icon_url)
        _ICON_EXECUTOR.submit(self._load_icon, icon_url, icon_frame, lbl_initial)

    @staticmethod
    def _icon_from_disk(icon_url: str) -> Optional[ctk.CTkImage]:
        disk_path = _icon_disk_path(icon_url)
        if not disk_path.exists():
            return None
        try:
            img = Image.open(disk_path)
            img.load()
        except OSError:
            return None
        ctk_img = ctk.CTkImage(img, size=(48, 48))
        _store_icon(icon_url, ctk_img)
        return ctk_img

    def _load_icon(self, icon_url: str, icon_frame, lbl_initial):
        try:
            ctk_img = self._icon_from_disk(icon_url)
            if ctk_img is None:
                resp = self.client.session.get(icon_url, timeout=8)
                resp.raise_for_status()
                img = Image.open(io.BytesIO(resp.content)).resize((48, 48), Image.LANCZOS)
                try:
                    _ICON_DISK_DIR.mkdir(parents=True, exist_ok=True)
                    img.save(_icon_disk_path(icon_url))
                except OSError as exc:
                    logger.debug("Icon disk cache write failed: %s", exc)
                ctk_img = ctk.CTkImage(img, size=(48, 48))
                _store_icon(icon_url, ctk_img)
            self.after(0, lambda: self._apply_icon(icon_frame, lbl_initial, ctk_img))
        except Exception as exc:
            logger.debug("Image fetch error: %s", exc)
        finally:
            with _ICONS_LOCK:
                _ICONS_IN_FLIGHT.discard(icon_url)

    def _apply_icon(self, icon_frame, lbl_initial, ctk_img):
        if not icon_frame.winfo_exists() or not lbl_initial.winfo_exists():
            return
        lbl_initial.configure(image=ctk_img, text="")

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------
    @staticmethod
    def _format_mrpack_summary(summary: dict) -> str:
        parts = [f"{summary['installed']} mods installed"]
        if summary.get("skipped_client"):
            parts.append(f"{summary['skipped_client']} client-only skipped")
        if summary.get("failed"):
            parts.append(f"{summary['failed']} failed")
        return ", ".join(parts)

    @staticmethod
    def _format_downloads(count: int) -> str:
        if count >= 1_000_000:
            return f"{count / 1_000_000:.1f}M"
        elif count >= 1_000:
            return f"{count / 1_000:.1f}K"
        return str(count)
