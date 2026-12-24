"""Unit tests for scansort.ui.singleton_window module."""

import logging
import threading
import tkinter as tk
from pathlib import Path

import pytest

from scansort.core.config import AppConfig
from scansort.ui import drop_zone, memory, review, settings
from scansort.ui.drop_zone import open_drop_zone_window
from scansort.ui.memory import open_memory_dialog
from scansort.ui.review import open_review_dialog
from scansort.ui.settings import open_settings_dialog
from scansort.ui.singleton_window import SingletonToplevel

_WINDOWS = {
    "settings": (open_settings_dialog, settings, "SettingsDialog", "_DIALOG_LOCK"),
    "review": (open_review_dialog, review, "ReviewDialog", "_DIALOG_LOCK"),
    "drop_zone": (
        open_drop_zone_window,
        drop_zone,
        "DropZoneWindow",
        "_DROP_ZONE_LOCK",
    ),
    "memory": (open_memory_dialog, memory, "MemoryDialog", "_MEMORY_LOCK"),
}


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    docs = tmp_path / "Documents"
    docs.mkdir()
    return AppConfig(watch_folder=tmp_path / "Inbox", documents_root=docs)


@pytest.fixture
def display():
    try:
        tk.Tk().destroy()
    except tk.TclError:
        pytest.skip("Tkinter display not available")


def test_registry_hooks_are_abstract():
    """The base class must require subclasses to supply their registry hooks."""
    with pytest.raises(NotImplementedError):
        SingletonToplevel._instance()
    with pytest.raises(NotImplementedError):
        SingletonToplevel._set_instance(None)
    with pytest.raises(NotImplementedError):
        SingletonToplevel._lock()


class _OwnThreadLock:
    """Raise where a real lock would wait for its own thread for ever."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def __enter__(self) -> None:
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("the window waits for its own lock")

    def __exit__(self, *exc_info) -> None:
        self._lock.release()


@pytest.mark.usefixtures("display")
@pytest.mark.parametrize("name", _WINDOWS)
def test_window_that_fails_to_open_leaves_nothing_behind(monkeypatch, config, name):
    """Its hidden root would stay tkinter's default root and break other windows."""
    opener, module, class_name, lock_name = _WINDOWS[name]
    events: list[str] = []

    class _RecordedTk(tk.Tk):
        def __init__(self) -> None:
            super().__init__()
            events.append("root created")

        def destroy(self) -> None:
            super().destroy()
            events.append("root destroyed")

    def _fail(self) -> None:
        raise ValueError("vault read failed")

    monkeypatch.setattr(tk, "_default_root", None)
    monkeypatch.setattr(tk, "Tk", _RecordedTk)
    monkeypatch.setattr(module, lock_name, _OwnThreadLock())
    monkeypatch.setattr(getattr(module, class_name), "_build_ui", _fail)

    with pytest.raises(ValueError, match="vault read failed"):
        opener(config=config)
    assert events == ["root created", "root destroyed"]
    assert tk._default_root is None


@pytest.mark.parametrize("name", _WINDOWS)
def test_open_window_is_focused_without_holding_its_lock(monkeypatch, config, name):
    """The window answers on its own thread, which needs the lock to close."""
    opener, module, class_name, lock_name = _WINDOWS[name]
    lock = getattr(module, lock_name)
    calls: list[tuple[str, bool]] = []

    class _OpenWindow:
        reload_queue = None

        def __getattr__(self, method: str):
            return lambda *args: calls.append((method, lock.locked())) or True

    window = _OpenWindow()
    (registry,) = (n for n in vars(module) if n.startswith("_ACTIVE_"))
    monkeypatch.setattr(module, registry, window)

    assert opener(config=config) is window
    assert {"deiconify", "lift", "focus_force"} <= {method for method, _ in calls}
    assert not any(held for _, held in calls)


@pytest.mark.usefixtures("display")
@pytest.mark.parametrize("name", ["settings", "review"])
def test_failing_button_is_logged_and_reported(monkeypatch, caplog, config, name):
    """The packaged app has no stderr, where Tk would print the error."""
    opener, module, class_name, _ = _WINDOWS[name]
    toasts: list[str] = []
    monkeypatch.setattr(
        "scansort.ui.singleton_window.show_toast",
        lambda title, body: toasts.append(body),
    )
    dialog = opener(config=config)
    try:
        button = tk.Button(dialog, command=lambda: {}["gone " + "AIza" + "x" * 35])
        with caplog.at_level(logging.ERROR):
            button.invoke()
    finally:
        dialog.destroy()

    assert "Traceback" in caplog.text
    assert "KeyError" in caplog.text
    assert "x" * 35 not in caplog.text
    assert toasts == ["That action failed. Details are in scansort.log."]
