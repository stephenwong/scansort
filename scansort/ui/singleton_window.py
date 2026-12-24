"""Shared lifecycle for singleton Tk top-level dialogs."""

import contextlib
import logging
import threading
import tkinter as tk
import traceback
from types import TracebackType

from scansort.platform.secrets import redact_secrets_from_text
from scansort.platform.toasts import show_toast

logger = logging.getLogger(__name__)


def report_callback_error(
    exc: type[BaseException], val: BaseException, tb: TracebackType | None
) -> None:
    """Log an unexpected error of a button command and tell the user about it.

    Tk prints such errors to stderr, which the packaged app does not have.
    """
    text = "".join(traceback.format_exception(exc, val, tb))
    logger.error("Unhandled error in a window:\n%s", redact_secrets_from_text(text))
    show_toast("ScanSort", "That action failed. Details are in scansort.log.")


def bring_to_front(window: tk.Toplevel) -> bool:
    """Show and focus *window*; return False when it no longer exists.

    Never call this while holding the lock of the window's registry: Tk answers
    on the window's own thread, which needs the same lock to close.
    """
    # Tkinter raises RuntimeError for a window whose event loop has ended.
    with contextlib.suppress(tk.TclError, RuntimeError):
        if window.winfo_exists():
            window.deiconify()
            window.lift()
            window.focus_force()
            return True
    return False


class SingletonToplevel(tk.Toplevel):
    """Tk top-level that owns (or attaches to) a root and guards its mainloop.

    Subclasses provide the registry accessor hooks so each module's existing
    singleton globals and lock remain the single source of truth (and the test
    seam). The base class centralizes root ownership, the redundant-mainloop
    guard, deregistration, and owned-root teardown.
    """

    def __init__(self, master: tk.Misc | None = None) -> None:
        self._owns_root = False
        self._mainloop_running = False
        if master is None:
            root = tk.Tk()
            root.report_callback_exception = report_callback_error
            root.withdraw()
            super().__init__(root)
            self._owns_root = True
        else:
            super().__init__(master)

    @classmethod
    def _instance(cls) -> "SingletonToplevel | None":
        raise NotImplementedError

    @classmethod
    def _set_instance(cls, value: "SingletonToplevel | None") -> None:
        raise NotImplementedError

    @classmethod
    def _lock(cls) -> threading.Lock:
        raise NotImplementedError

    @classmethod
    def focus_existing(cls) -> "SingletonToplevel | None":
        """Focus and return the live registered instance, or None if absent/dead."""
        with cls._lock():
            existing = cls._instance()
        if existing is not None and bring_to_front(existing):
            return existing
        return None

    @classmethod
    def register_or_existing(cls, dialog: "SingletonToplevel") -> "SingletonToplevel":
        """Register *dialog*, or discard it in favour of a racing live instance."""
        dead: SingletonToplevel | None = None
        while True:
            with cls._lock():
                existing = cls._instance()
                if existing is None or existing is dead:
                    cls._set_instance(dialog)
                    return dialog
            if bring_to_front(existing):
                break
            dead = existing
        # Discard the loser outside the lock: destroy() re-acquires it.
        dialog.destroy()
        return existing

    def mainloop(self, n: int = 0) -> None:
        """Run Tkinter mainloop safely, ignoring redundant concurrent calls."""
        lock = self._lock()
        with lock:
            if self._mainloop_running:
                return
            self._mainloop_running = True
        try:
            super().mainloop(n)
        finally:
            with lock:
                self._mainloop_running = False

    def destroy(self) -> None:
        """Destroy the window, deregister it, and tear down an owned root."""
        with self._lock():
            if self._instance() is self:
                self._set_instance(None)
        self._tear_down()

    def _tear_down(self) -> None:
        """Destroy the window and its owned root without touching the registry."""
        with contextlib.suppress(tk.TclError):
            super().destroy()
        if self._owns_root and self.master:
            with contextlib.suppress(tk.TclError):
                self.master.destroy()
