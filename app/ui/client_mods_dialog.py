"""Mods for Players: which of the server's mods a player's game also needs,
and a zip of them (with install notes) to hand out.

A modded server turns away clients that lack its content mods, without
saying which jars those are; this is where the admin finds out and gets a
file to send to friends.
"""

import logging
import os
import threading
import tkinter as tk
from tkinter import filedialog

import customtkinter as ctk

from app.core.app_config import AppConfig
from app.services import client_mods
from app.services.client_mods import OPTIONAL, REQUIRED, SERVER_ONLY, SIDE_LABELS, UNKNOWN
from app.services.modrinth import ModrinthClient
from app.ui.toast import Toast
from app.ui.ui_components import (
    ScrollableFrame, ZBBDialog, ZBBToplevel, center_on_parent, dialog_buttons, dialog_header,
)
from app.ui.win_effects import apply_rounded_corners

logger = logging.getLogger(__name__)

# side -> (chip background, chip text)
_CHIPS = {
    REQUIRED: (AppConfig.COLOR_BADGE_WARNING_BG, AppConfig.COLOR_BADGE_WARNING_TEXT),
    UNKNOWN: (AppConfig.COLOR_BADGE_NEUTRAL_BG, AppConfig.COLOR_BADGE_NEUTRAL_TEXT),
    OPTIONAL: (AppConfig.COLOR_BADGE_BG, AppConfig.COLOR_BADGE_TEXT),
    SERVER_ONLY: (AppConfig.COLOR_BADGE_NEUTRAL_BG, AppConfig.COLOR_BADGE_NEUTRAL_TEXT),
}
# Ticked by default: what a player cannot join without, plus what could not
# be classified. Optional mods are the admin's call.
_DEFAULT_ON = (REQUIRED, UNKNOWN)


class ClientModsDialog(ZBBToplevel):
    def __init__(self, parent, server_name: str, mc_version: str, loader: str, join_address: str = ""):
        super().__init__(parent)
        self._server = server_name
        self._mc_version = mc_version
        self._loader = loader
        self._address = join_address or ""
        self._mods = []
        self._checks = {}
        self.title("Mods for Players")
        self.geometry("560x520")
        center_on_parent(self, parent, 560, 520)
        self.minsize(480, 380)
        self.resizable(True, True)

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)
        loader_name = (loader or "").title()
        header, _, _ = dialog_header(self, "Mods for Players", f"{server_name} · Minecraft {mc_version} · {loader_name}")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(14, 4))

        self._lbl_intro = ctk.CTkLabel(
            self, anchor="w", justify="left", font=AppConfig.FONT_BODY_SMALL, text_color=AppConfig.COLOR_TEXT_GRAY,
            wraplength=500,
            text=f"To join, players need Minecraft {mc_version} with {loader_name} and the mods ticked below. "
                 "Save them as a zip and send it to your players.")
        self._lbl_intro.grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 8))
        self.bind("<Configure>", self._rewrap, add="+")

        self._body = ctk.CTkFrame(self, corner_radius=AppConfig.RADIUS_CARD, border_width=0,
                                  fg_color=(AppConfig.COLOR_BG_CARD_LIGHT, AppConfig.COLOR_BG_CARD_DARK))
        self._body.grid(row=2, column=0, sticky="nsew", padx=20)
        self._body.grid_columnconfigure(0, weight=1)
        self._body.grid_rowconfigure(0, weight=1)
        self._lbl_loading = ctk.CTkLabel(self._body, text="Checking which mods players need…",
                                         text_color=AppConfig.COLOR_TEXT_GRAY)
        self._lbl_loading.grid(row=0, column=0)

        self._lbl_summary = ctk.CTkLabel(self, text="", anchor="w", font=AppConfig.FONT_BODY_SMALL,
                                         text_color=AppConfig.COLOR_TEXT_GRAY)
        self._lbl_summary.grid(row=3, column=0, sticky="ew", padx=22, pady=(6, 0))

        buttons, self._btn_save, _ = dialog_buttons(self, "Save .zip…", self._save, "Close", self.destroy,
                                                    primary_width=130)
        buttons.grid(row=4, column=0, sticky="ew", padx=20, pady=(8, 16))
        self._btn_save.configure(state="disabled")

        apply_rounded_corners(self)
        self.transient(parent)
        threading.Thread(target=self._load, daemon=True, name="ClientModsScan").start()

    def _rewrap(self, event):
        if event.widget is self:
            width = int(self._lbl_intro._reverse_widget_scaling(event.width)) - 44
            if width > 100 and abs(width - self._lbl_intro.cget("wraplength")) > 4:
                self._lbl_intro.configure(wraplength=width)

    # ------------------------------------------------------------------
    def _post(self, fn) -> None:
        def _run():
            if self.winfo_exists():
                fn()
        try:
            self.after(0, _run)
        except (RuntimeError, tk.TclError) as e:
            logger.debug("Dialog closed before the mod scan finished: %s", e)

    def _load(self):
        try:
            mods = client_mods.classify_mods(self._server, ModrinthClient())
        except Exception as e:
            logger.exception("Client mod classification failed")
            self._post(lambda e=e: self._lbl_loading.configure(text=f"Could not read the mods: {e}"))
            return
        self._post(lambda: self._render(mods))

    def _render(self, mods):
        self._mods = mods
        if not mods:
            self._lbl_loading.configure(text="This server has no mods installed.")
            return
        # Built off-screen and swapped in: no row-by-row pop-in.
        listing = ScrollableFrame(self._body, fg_color="transparent", corner_radius=0)
        listing.grid_columnconfigure(0, weight=1)
        for row, mod in enumerate(mods):
            var = ctk.BooleanVar(value=mod.side in _DEFAULT_ON)
            self._checks[mod.filename] = var
            check = ctk.CTkCheckBox(listing, text=mod.name, variable=var, command=self._update_summary,
                                    font=AppConfig.FONT_BODY, checkbox_width=18, checkbox_height=18,
                                    state="disabled" if mod.side == SERVER_ONLY else "normal")
            check.grid(row=row, column=0, sticky="w", padx=(6, 8), pady=4)
            background, foreground = _CHIPS[mod.side]
            ctk.CTkLabel(listing, text=SIDE_LABELS[mod.side], font=AppConfig.FONT_MICRO, fg_color=background,
                         text_color=foreground, corner_radius=AppConfig.RADIUS_BADGE, padx=8, pady=2).grid(
                row=row, column=1, sticky="e", padx=(0, 6))
        listing.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)
        listing.update_idletasks()
        self._lbl_loading.destroy()
        self._update_summary()

    def _selected(self) -> list:
        return [mod for mod in self._mods if self._checks[mod.filename].get()]

    def _update_summary(self):
        selected = self._selected()
        needed = sum(1 for mod in self._mods if mod.side == REQUIRED)
        text = f"{needed} needed by players · {len(selected)} selected"
        if any(mod.side == UNKNOWN for mod in self._mods):
            text += " · \"Unknown\" could not be checked and is included to be safe"
        self._lbl_summary.configure(text=text)
        self._btn_save.configure(state="normal" if selected else "disabled")

    def _save(self):
        selected = self._selected()
        if not selected:
            return
        dest = filedialog.asksaveasfilename(
            parent=self, title="Save mods for players", defaultextension=".zip",
            initialfile=f"{self._server}-mods-{self._mc_version}.zip", filetypes=[("Zip archive", "*.zip")])
        if not dest:
            return
        self._btn_save.configure(state="disabled", text="Saving…")

        def work():
            try:
                client_mods.build_client_pack(self._server, selected, dest, self._mc_version, self._loader,
                                              address=self._address)
            except OSError as e:
                self._post(lambda e=e: self._done(False, str(e)))
                return
            self._post(lambda: self._done(True, dest))

        threading.Thread(target=work, daemon=True, name="ClientModsPack").start()

    def _done(self, ok: bool, detail: str):
        self._btn_save.configure(state="normal", text="Save .zip…")
        if ok:
            Toast.show(self.master.winfo_toplevel(), f"Saved {os.path.basename(detail)}", toast_type="success")
        else:
            ZBBDialog.info(self, "Mods for Players", f"Could not save the zip.\n\n{detail}", kind="error")
