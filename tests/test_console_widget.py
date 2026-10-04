"""ConsoleWidget renders queued lines in batches and never drops a backlog."""

import threading
import time
import tkinter as tk

import pytest

ctk = pytest.importorskip("customtkinter")

from app.ui.ui_components import ConsoleWidget  # noqa: E402


@pytest.fixture(scope="module")
def root():
    # One Tk interpreter for the module: creating one per test makes Tcl's
    # init intermittently fail on Windows ("Can't find a usable init.tcl").
    try:
        win = ctk.CTk()
    except tk.TclError as e:
        pytest.skip(f"no display: {e}")
    win.geometry("500x300")
    yield win
    win.destroy()


def _console(root, max_lines=50):
    for child in root.winfo_children():
        child.destroy()
    console = ConsoleWidget(root, max_lines=max_lines)
    console.pack(fill="both", expand=True)
    root.update()
    return console


def _pump(root, seconds=0.25):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        root.update()
        time.sleep(0.01)


def _text(console):
    return console.get("1.0", "end-1c")


def test_lines_are_batched_into_one_flush(root):
    console = _console(root)
    for i in range(20):
        console.log(f"line {i}")
    assert _text(console) == ""  # nothing rendered synchronously
    _pump(root)
    assert _text(console).splitlines() == [f"> line {i}" for i in range(20)]


def test_lines_keep_their_category_tags(root):
    console = _console(root)
    console.log("[Server thread/ERROR]: boom")
    console.log("Steve joined the game")
    _pump(root)
    assert console.tag_ranges("line_error") and console.tag_ranges("line_join")


def test_burst_is_trimmed_to_max_lines(root):
    console = _console(root, max_lines=50)
    for i in range(500):
        console.log(f"line {i}")
    _pump(root)
    lines = _text(console).splitlines()
    assert len(lines) <= 50 and lines[-1] == "> line 499"


def test_backlog_survives_a_minimised_window(root):
    console = _console(root, max_lines=400)
    console._is_paused = True  # what <Unmap> on the toplevel sets
    for i in range(300):
        console.log(f"line {i}")
    _pump(root)
    assert _text(console) == ""
    console._is_paused = False
    console._flush_pending()  # what <Map> triggers
    lines = _text(console).splitlines()
    assert len(lines) == 300 and lines[0] == "> line 0"


def test_log_from_worker_thread_is_dropped_without_error_when_no_mainloop(root):
    # Outside mainloop a cross-thread after() raises; the line must stay
    # queued rather than propagate into the caller (the server reader thread).
    console = _console(root)
    errors = []

    def worker():
        try:
            console.log("from thread")
        except Exception as e:  # pragma: no cover - the assertion below reports it
            errors.append(e)

    t = threading.Thread(target=worker)
    t.start()
    t.join(5)
    assert errors == []
    console.log("from main")
    _pump(root)
    assert _text(console).splitlines() == ["> from thread", "> from main"]


def test_search_matches_follow_trimmed_lines(root):
    console = _console(root, max_lines=10)
    for i in range(10):
        console.log(f"needle {i}")
    _pump(root)
    console.highlight("needle")
    for i in range(10, 16):
        console.log(f"needle {i}")
    _pump(root)
    for pos in console._search_matches:
        assert console.get(pos, f"{pos}+6c") == "needle"
