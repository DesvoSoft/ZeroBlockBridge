"""Performance tab: memory, TPS and players over time, with lag warnings.

Reads ZBBManager.performance (see services/performance_history) and redraws
on a timer while the tab is showing. TPS comes from spark when the server
runs it (services/spark_monitor); the rest needs nothing from the server.
"""

import datetime
import logging
import tkinter as tk
import webbrowser

import customtkinter as ctk

from app.core.app_config import AppConfig
from app.services.performance_history import summarize
from app.ui.icons import icon
from app.ui.toast import Toast
from app.ui.ui_components import ToolTip, ZBBDialog, resolve_color

logger = logging.getLogger(__name__)

# label -> window (None = everything kept)
WINDOWS = {
    "15 min": datetime.timedelta(minutes=15),
    "1 hour": datetime.timedelta(hours=1),
    "6 hours": datetime.timedelta(hours=6),
    "All": None,
}
_REFRESH_MS = 5000
_PAD_LEFT, _PAD_RIGHT, _PAD_TOP, _PAD_BOTTOM = 52, 10, 8, 18
_FULL_TPS = 20.0


def plot_points(times, values, t_start, t_end, v_max, width, height):
    """Canvas (x, y) for each (time, value), inside the padded plot area.
    Pure geometry, so it can be tested without a display."""
    plot_w = max(1.0, width - _PAD_LEFT - _PAD_RIGHT)
    plot_h = max(1.0, height - _PAD_TOP - _PAD_BOTTOM)
    span = max(1e-9, (t_end - t_start).total_seconds())
    top = max(1e-9, float(v_max))
    points = []
    for moment, value in zip(times, values):
        fraction_x = min(1.0, max(0.0, (moment - t_start).total_seconds() / span))
        fraction_y = min(1.0, max(0.0, value / top))
        points.append((_PAD_LEFT + fraction_x * plot_w, _PAD_TOP + (1.0 - fraction_y) * plot_h))
    return points


def memory_label(megabytes: float) -> str:
    """"850 MB" / "1.5 GB": short enough for an axis tick."""
    if megabytes >= 1024:
        return f"{megabytes / 1024:.1f} GB"
    return f"{int(round(megabytes))} MB"


def nice_ceiling(value: float) -> float:
    """Round a chart maximum up to 1, 2, 2.5 or 5 times a power of ten."""
    if value <= 0:
        return 1.0
    magnitude = 10 ** len(str(int(value))) / 10
    for step in (1, 2, 2.5, 5, 10):
        if value <= step * magnitude:
            return step * magnitude
    return 10 * magnitude


class PerformancePanel(ctk.CTkFrame):
    def __init__(self, master, zbb_manager, get_memory_limit_mb, is_showing, **kwargs):
        super().__init__(master, fg_color="transparent", **kwargs)
        self._manager = zbb_manager
        self._get_memory_limit_mb = get_memory_limit_mb
        self._is_showing = is_showing
        self._refresh_job = None
        self._redraw_job = None

        self.grid_columnconfigure(0, weight=3, uniform="charts")
        self.grid_columnconfigure(1, weight=2, uniform="charts")
        self.grid_rowconfigure(2, weight=1)
        self.grid_rowconfigure(3, weight=1)

        # --- controls ---
        controls = ctk.CTkFrame(self, fg_color="transparent")
        controls.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        self._window = ctk.StringVar(value="1 hour")
        ctk.CTkSegmentedButton(controls, values=list(WINDOWS), variable=self._window, height=28,
                               font=AppConfig.FONT_CAPTION, command=lambda _v: self.refresh()).pack(side="left")

        ghost = dict(height=28, corner_radius=AppConfig.RADIUS_BTN, fg_color=AppConfig.COLOR_BTN_GHOST,
                     hover_color=AppConfig.COLOR_BTN_GHOST_HOVER, text_color=AppConfig.COLOR_TEXT_PRIMARY,
                     font=AppConfig.FONT_CAPTION)
        self._btn_report = ctk.CTkButton(controls, text="Open report", width=100, image=icon("link", 12),
                                         command=self._open_report, **ghost)
        self._btn_profiler = ctk.CTkButton(controls, text="Start profiler", width=110, command=self._toggle_profiler,
                                           **ghost)
        self._btn_profiler.pack(side="right")
        self._profiler_tip = ToolTip(self._btn_profiler, "")
        self._btn_health = ctk.CTkButton(controls, text="Health report", width=110, command=self._health, **ghost)
        self._btn_health.pack(side="right", padx=(0, 6))
        self._health_tip = ToolTip(self._btn_health, "")

        # --- tiles ---
        tiles = ctk.CTkFrame(self, fg_color="transparent")
        tiles.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        self._tiles = {}
        for column, (key, caption) in enumerate((
                ("memory", "Memory now"), ("peak", "Peak memory"), ("tps", "TPS"),
                ("mspt", "Tick time"), ("players", "Peak players"), ("lag", "Lag warnings"))):
            tiles.grid_columnconfigure(column, weight=1, uniform="tiles")
            tile = ctk.CTkFrame(tiles, corner_radius=AppConfig.RADIUS_BTN, border_width=0,
                                fg_color=(AppConfig.COLOR_BG_SIDEBAR_LIGHT, AppConfig.COLOR_BG_DARK))
            tile.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 6, 0))
            value = ctk.CTkLabel(tile, text="—", font=AppConfig.FONT_LABEL, anchor="w", height=18)
            value.pack(fill="x", padx=8, pady=(5, 0))
            ctk.CTkLabel(tile, text=caption, font=AppConfig.FONT_MICRO, anchor="w", height=14,
                         text_color=AppConfig.COLOR_TEXT_GRAY).pack(fill="x", padx=8, pady=(0, 5))
            self._tiles[key] = value

        # --- charts: memory (left, tall) | TPS over players (right) ---
        self._memory_canvas = self._chart("Memory", row=2, column=0, rowspan=2, padx=(0, 6))
        self._tps_canvas = self._chart("TPS", row=2, column=1, pady=(0, 6))
        self._players_canvas = self._chart("Players online", row=3, column=1)
        for canvas in (self._memory_canvas, self._tps_canvas, self._players_canvas):
            canvas.bind("<Configure>", self._schedule_redraw, add="+")

        self.bind("<Destroy>", self._on_destroy, add="+")
        self.refresh()

    def _chart(self, title, row, column, rowspan=1, padx=0, pady=0) -> tk.Canvas:
        frame = ctk.CTkFrame(self, corner_radius=AppConfig.RADIUS_BTN, border_width=0,
                             fg_color=(AppConfig.COLOR_BG_SIDEBAR_LIGHT, AppConfig.COLOR_BG_DARK))
        frame.grid(row=row, column=column, rowspan=rowspan, sticky="nsew", padx=padx, pady=pady)
        ctk.CTkLabel(frame, text=title, font=AppConfig.FONT_MICRO, anchor="w", height=14,
                     text_color=AppConfig.COLOR_TEXT_GRAY).pack(fill="x", padx=10, pady=(5, 0))
        canvas = tk.Canvas(frame, highlightthickness=0, bd=0, height=40, width=80)
        canvas.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        return canvas

    # ------------------------------------------------------------------ lifecycle
    def _on_destroy(self, event):
        if event.widget is not self:
            return
        for job in (self._refresh_job, self._redraw_job):
            if job is not None:
                try:
                    self.after_cancel(job)
                except tk.TclError as e:
                    logger.debug("Performance timer already cancelled: %s", e)

    def _schedule_redraw(self, _event=None):
        # A resize sends a burst of <Configure>; draw once it settles.
        if self._redraw_job is not None:
            self.after_cancel(self._redraw_job)
        self._redraw_job = self.after(60, self._redraw)

    def refresh(self):
        """Redraw now and keep refreshing while the tab is showing."""
        if self._refresh_job is not None:
            self.after_cancel(self._refresh_job)
            self._refresh_job = None
        if not self.winfo_exists():
            return
        self._redraw()
        self._refresh_job = self.after(_REFRESH_MS, self._tick)

    def _tick(self):
        self._refresh_job = None
        if not self.winfo_exists():
            return
        if self._is_showing():
            self._redraw()
        self._refresh_job = self.after(_REFRESH_MS, self._tick)

    # ------------------------------------------------------------------ spark actions
    def _health(self):
        if self._manager.spark.health_report():
            Toast.show(self.winfo_toplevel(), "Health report printed in the Console tab.", toast_type="info")

    def _toggle_profiler(self):
        spark = self._manager.spark
        if spark.profiling:
            if spark.stop_profiler():
                Toast.show(self.winfo_toplevel(), "Stopping the profiler; the report link will appear here.",
                           toast_type="info")
        else:
            if not ZBBDialog.confirm(
                    self.winfo_toplevel(), "Start Profiler",
                    "spark records what the server spends its time on.\n\n"
                    "When you stop it, spark uploads the report to spark.lucko.me and gives a link "
                    "anyone with that link can open.",
                    confirm_text="Start"):
                return
            spark.start_profiler()
        self._sync_actions()

    def _open_report(self):
        url = self._manager.spark.report_url
        if url:
            webbrowser.open(url)

    def _sync_actions(self):
        spark = self._manager.spark
        state = "normal" if spark.active else "disabled"
        hint = "" if spark.active else "Needs spark on a running server (bundled with Paper/Purpur 1.21+, a mod on Fabric/Forge)"
        self._btn_health.configure(state=state)
        self._btn_profiler.configure(state=state, text="Stop profiler" if spark.profiling else "Start profiler")
        self._health_tip.text = hint or "Print spark's health report in the Console tab"
        self._profiler_tip.text = hint or "Record what the server spends its tick time on"
        if spark.report_url and not self._btn_report.winfo_manager():
            self._btn_report.pack(side="right", padx=(0, 6))
        elif not spark.report_url and self._btn_report.winfo_manager():
            self._btn_report.pack_forget()

    # ------------------------------------------------------------------ drawing
    def _redraw(self):
        self._redraw_job = None
        if not self.winfo_exists():
            return
        self._sync_actions()
        window = WINDOWS.get(self._window.get())
        snapshot = self._manager.performance.snapshot(window)
        samples, lag_spikes, tps = snapshot["samples"], snapshot["lag_spikes"], snapshot["tps"]

        megabyte = 1024 * 1024
        summary = summarize(samples)
        self._tiles["memory"].configure(text=memory_label(summary["current_memory"] / megabyte) if samples else "—")
        self._tiles["peak"].configure(text=memory_label(summary["peak_memory"] / megabyte) if samples else "—")
        self._tiles["players"].configure(text=str(summary["peak_players"]) if samples else "—")
        self._tiles["lag"].configure(
            text=str(len(lag_spikes)),
            text_color=AppConfig.COLOR_STATUS_ERROR if lag_spikes else AppConfig.COLOR_TEXT_PRIMARY)
        latest = tps[-1] if tps else None
        low = latest is not None and latest.tps < 18
        self._tiles["tps"].configure(
            text=f"{latest.tps:.1f}" if latest else "—",
            text_color=AppConfig.COLOR_STATUS_ERROR if low else AppConfig.COLOR_TEXT_PRIMARY)
        self._tiles["mspt"].configure(text=f"{latest.mspt_median:.1f} ms" if latest else "—")

        now = datetime.datetime.now()
        if window is not None:
            t_start, t_end = now - window, now
        elif samples:
            t_start, t_end = samples[0].time, max(now, samples[-1].time)
        else:
            t_start, t_end = now - datetime.timedelta(minutes=15), now

        server = snapshot["server"] or self._manager.current_server
        limit = self._get_memory_limit_mb(server) if server else None
        memory_mb = [s.memory_bytes / megabyte for s in samples]
        top_mb = nice_ceiling(max([*memory_mb, limit or 0, 1]) * 1.05)
        self._plot(self._memory_canvas, [s.time for s in samples], memory_mb, t_start, t_end, top_mb,
                   AppConfig.COLOR_STATUS_ONLINE, memory_label, limit=limit, lag_spikes=lag_spikes,
                   empty="No data yet.\nStart the server to begin recording.")

        self._plot(self._tps_canvas, [s.time for s in tps], [min(s.tps, _FULL_TPS) for s in tps], t_start, t_end,
                   _FULL_TPS, AppConfig.COLOR_STATUS_ONLINE, lambda v: f"{v:.0f}",
                   empty="" if not samples else "Waiting for spark…" if self._manager.spark.active
                   else "TPS needs spark\non this server.")

        players = [s.players for s in samples]
        self._plot(self._players_canvas, [s.time for s in samples], players, t_start, t_end,
                   max(4, max(players, default=0) + 1), AppConfig.COLOR_ACCENT_AMBER,
                   lambda v: str(int(round(v))), stepped=True, empty="")

    def _plot(self, canvas, times, values, t_start, t_end, v_max, color, label, limit=None,
              lag_spikes=(), stepped=False, empty=""):
        canvas.delete("all")
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width < 60 or height < 36:
            return
        canvas.configure(bg=resolve_color((AppConfig.COLOR_BG_SIDEBAR_LIGHT, AppConfig.COLOR_BG_DARK)))
        grid = resolve_color((AppConfig.COLOR_BORDER_LIGHT, AppConfig.COLOR_BORDER_DARK))
        text = resolve_color(AppConfig.COLOR_TEXT_GRAY)
        font = AppConfig.FONT_MICRO
        left, right = _PAD_LEFT, width - _PAD_RIGHT
        top, bottom = _PAD_TOP, height - _PAD_BOTTOM

        for fraction in (0.0, 0.5, 1.0):
            y = bottom - fraction * (bottom - top)
            canvas.create_line(left, y, right, y, fill=grid)
            canvas.create_text(left - 6, y, text=label(v_max * fraction), anchor="e", fill=text, font=font)
        for fraction, anchor in ((0.0, "w"), (1.0, "e")):
            moment = t_start + (t_end - t_start) * fraction
            canvas.create_text(left + fraction * (right - left), height - 1, text=moment.strftime("%H:%M"),
                               anchor="s" + anchor, fill=text, font=font)

        if limit:
            (_x, y), = plot_points([t_start], [limit], t_start, t_end, v_max, width, height)
            canvas.create_line(left, y, right, y, fill=text, dash=(4, 3))
            canvas.create_text(right, y - 2, text="allocated", anchor="se", fill=text, font=font)

        spike_color = resolve_color(AppConfig.COLOR_STATUS_ERROR)
        for (x, _y) in plot_points(list(lag_spikes), [0] * len(lag_spikes), t_start, t_end, v_max, width, height):
            # Solid line plus a marker at the top: a lag warning at that moment.
            canvas.create_line(x, top, x, bottom, fill=spike_color)
            canvas.create_polygon(x - 4, top, x + 4, top, x, top + 6, fill=spike_color, outline=spike_color)

        if not times:
            if empty:
                canvas.create_text((left + right) / 2, (top + bottom) / 2, fill=text, font=AppConfig.FONT_CAPTION,
                                   text=empty, justify="center")
            return

        points = plot_points(times, values, t_start, t_end, v_max, width, height)
        if stepped and len(points) > 1:
            # Player counts change in steps, not along a slope.
            stepped_points = [points[0]]
            for (x, y), (_px, previous_y) in zip(points[1:], points[:-1]):
                stepped_points += [(x, previous_y), (x, y)]
            points = stepped_points
        line_color = resolve_color(color)
        if len(points) == 1:
            x, y = points[0]
            canvas.create_oval(x - 2, y - 2, x + 2, y + 2, fill=line_color, outline=line_color)
        else:
            canvas.create_line(*[coordinate for point in points for coordinate in point],
                               fill=line_color, width=2, joinstyle="round")
