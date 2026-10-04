"""Performance dialog: memory and players over time, with lag warnings.

Reads ZBBManager.performance (see services/performance_history) and redraws
on a timer; it never talks to the server.
"""

import datetime
import logging
import tkinter as tk

import customtkinter as ctk

from app.core.app_config import AppConfig
from app.services.performance_history import summarize
from app.ui.ui_components import ZBBToplevel, center_on_parent, dialog_header, resolve_color
from app.ui.win_effects import apply_rounded_corners

logger = logging.getLogger(__name__)

# label -> window (None = everything kept)
WINDOWS = {
    "15 min": datetime.timedelta(minutes=15),
    "1 hour": datetime.timedelta(hours=1),
    "6 hours": datetime.timedelta(hours=6),
    "All": None,
}
_REFRESH_MS = 5000
_PAD_LEFT, _PAD_RIGHT, _PAD_TOP, _PAD_BOTTOM = 58, 12, 10, 20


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


class PerformanceDialog(ZBBToplevel):
    def __init__(self, parent, zbb_manager, memory_limit_mb=None):
        super().__init__(parent)
        self._manager = zbb_manager
        self._memory_limit_mb = memory_limit_mb
        self._refresh_job = None
        self.title("Performance")
        self.geometry("720x560")
        center_on_parent(self, parent, 720, 560)
        self.minsize(560, 460)
        self.resizable(True, True)
        self.protocol("WM_DELETE_WINDOW", self.destroy)

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=3)
        self.grid_rowconfigure(4, weight=2)

        header, _, self._lbl_server = dialog_header(self, "Performance", "")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(14, 6))

        self._window = ctk.StringVar(value="1 hour")
        selector = ctk.CTkSegmentedButton(self, values=list(WINDOWS), variable=self._window, height=30,
                                          font=AppConfig.FONT_CAPTION, command=lambda _v: self._redraw())
        selector.grid(row=1, column=0, sticky="w", padx=20, pady=(0, 8))

        stats = ctk.CTkFrame(self, fg_color="transparent")
        stats.grid(row=2, column=0, sticky="ew", padx=20, pady=(0, 8))
        self._tiles = {}
        for column, (key, caption) in enumerate((
                ("current", "Memory now"), ("peak", "Peak memory"), ("average", "Average memory"),
                ("players", "Peak players"), ("lag", "Lag warnings"))):
            stats.grid_columnconfigure(column, weight=1, uniform="tiles")
            tile = ctk.CTkFrame(stats, corner_radius=AppConfig.RADIUS_CARD, border_width=0,
                                fg_color=(AppConfig.COLOR_BG_CARD_LIGHT, AppConfig.COLOR_BG_CARD_DARK))
            tile.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 6, 0))
            value = ctk.CTkLabel(tile, text="—", font=AppConfig.FONT_HEADING_SMALL, anchor="w")
            value.pack(fill="x", padx=10, pady=(8, 0))
            ctk.CTkLabel(tile, text=caption, font=AppConfig.FONT_MICRO, anchor="w",
                         text_color=AppConfig.COLOR_TEXT_GRAY).pack(fill="x", padx=10, pady=(0, 8))
            self._tiles[key] = value

        self._memory_canvas = self._chart(row=3, title="Memory")
        self._players_canvas = self._chart(row=4, title="Players online")

        self._lbl_note = ctk.CTkLabel(
            self, anchor="w", justify="left", font=AppConfig.FONT_CAPTION, text_color=AppConfig.COLOR_TEXT_GRAY,
            text="Sampled every 30 seconds while the server runs. Kept until the app closes.")
        self._lbl_note.grid(row=5, column=0, sticky="ew", padx=20, pady=(4, 14))

        for canvas in (self._memory_canvas, self._players_canvas):
            canvas.bind("<Configure>", lambda _e: self._redraw(), add="+")

        apply_rounded_corners(self)
        self.transient(parent)
        self._refresh()

    def _chart(self, row: int, title: str) -> tk.Canvas:
        frame = ctk.CTkFrame(self, corner_radius=AppConfig.RADIUS_CARD, border_width=0,
                             fg_color=(AppConfig.COLOR_BG_CARD_LIGHT, AppConfig.COLOR_BG_CARD_DARK))
        frame.grid(row=row, column=0, sticky="nsew", padx=20, pady=(0, 8))
        ctk.CTkLabel(frame, text=title, font=AppConfig.FONT_CAPTION, anchor="w",
                     text_color=AppConfig.COLOR_TEXT_GRAY).pack(fill="x", padx=12, pady=(6, 0))
        canvas = tk.Canvas(frame, highlightthickness=0, bd=0, height=60)
        canvas.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        return canvas

    # ------------------------------------------------------------------
    def destroy(self):
        if self._refresh_job is not None:
            try:
                self.after_cancel(self._refresh_job)
            except tk.TclError as e:
                logger.debug("Performance refresh already cancelled: %s", e)
            self._refresh_job = None
        super().destroy()

    def _refresh(self):
        self._refresh_job = None
        if not self.winfo_exists():
            return
        self._redraw()
        self._refresh_job = self.after(_REFRESH_MS, self._refresh)

    def _redraw(self):
        window = WINDOWS.get(self._window.get())
        snapshot = self._manager.performance.snapshot(window)
        samples, lag_spikes = snapshot["samples"], snapshot["lag_spikes"]
        self._lbl_server.configure(text=snapshot["server"] or "No server has run in this session yet")

        summary = summarize(samples)
        megabyte = 1024 * 1024
        for key, field in (("current", "current_memory"), ("peak", "peak_memory"), ("average", "average_memory")):
            self._tiles[key].configure(text=memory_label(summary[field] / megabyte) if samples else "—")
        self._tiles["players"].configure(text=str(summary["peak_players"]) if samples else "—")
        self._tiles["lag"].configure(
            text=str(len(lag_spikes)),
            text_color=AppConfig.COLOR_STATUS_ERROR if lag_spikes else AppConfig.COLOR_TEXT_PRIMARY)

        now = datetime.datetime.now()
        if window is not None:
            t_start, t_end = now - window, now
        elif samples:
            t_start, t_end = samples[0].time, max(now, samples[-1].time)
        else:
            t_start, t_end = now - datetime.timedelta(minutes=15), now

        memory_mb = [s.memory_bytes / megabyte for s in samples]
        top_mb = nice_ceiling(max([*memory_mb, self._memory_limit_mb or 0, 1]) * 1.05)
        self._draw(self._memory_canvas, samples, memory_mb, t_start, t_end, top_mb,
                   AppConfig.COLOR_STATUS_ONLINE, memory_label,
                   limit=self._memory_limit_mb, lag_spikes=lag_spikes)

        players = [s.players for s in samples]
        self._draw(self._players_canvas, samples, players, t_start, t_end, max(4, max(players, default=0) + 1),
                   AppConfig.COLOR_ACCENT_AMBER, lambda v: str(int(round(v))), stepped=True)

    def _draw(self, canvas, samples, values, t_start, t_end, v_max, color, label, limit=None,
              lag_spikes=(), stepped=False):
        canvas.delete("all")
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width < 40 or height < 30:
            return
        canvas.configure(bg=resolve_color((AppConfig.COLOR_BG_CARD_LIGHT, AppConfig.COLOR_BG_CARD_DARK)))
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
            canvas.create_text(left + fraction * (right - left), height - 2, text=moment.strftime("%H:%M"),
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

        if not samples:
            canvas.create_text((left + right) / 2, (top + bottom) / 2, fill=text, font=AppConfig.FONT_CAPTION,
                               text="No data yet. Start the server to begin recording.")
            return

        points = plot_points([s.time for s in samples], values, t_start, t_end, v_max, width, height)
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
