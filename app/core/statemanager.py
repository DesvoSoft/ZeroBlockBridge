import threading


class TunnelStatusDebouncer:
    """Drops tunnel status updates identical to the one already shown.

    The agent repeats the same status many times; a real change is never
    dropped. (It used to discard anything arriving within 200 ms of the
    previous update, so "Offline" -> "Starting..." on a quick stop/start, or
    the final "Error" right after "Starting...", never reached the UI.)
    """

    def __init__(self):
        self._last: tuple = None
        self._lock = threading.Lock()

    def schedule_update(self, new_status: dict) -> bool:
        current = (new_status.get("status"), new_status.get("ip"), new_status.get("dns"),
                   new_status.get("is_guest"))
        with self._lock:
            if current == self._last:
                return False
            self._last = current
        return True

    def reset(self) -> None:
        """Forget the last status (after an update applied outside the debouncer)."""
        with self._lock:
            self._last = None

    def current_status(self) -> dict:
        with self._lock:
            return {"status": self._last[0]} if self._last and self._last[0] else None


_default_debouncer = TunnelStatusDebouncer()


def schedule_update(new_status: dict) -> bool:
    return _default_debouncer.schedule_update(new_status)


def reset() -> None:
    _default_debouncer.reset()


def current_status() -> dict:
    return _default_debouncer.current_status()
