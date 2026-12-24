"""Windows native toast notifications backed by the optional ``windows`` (PyWinRT) extra.

The WinRT projection packages are imported lazily on Windows. Off-Windows
development and CI runs exercise every reachable path through injected fake
``winrt`` modules, while real WinRT display calls are confined to
``WindowsToastBackend``.
"""

import logging
import os
import sys
import threading
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote
from xml.sax.saxutils import escape, quoteattr

logger = logging.getLogger(__name__)

# Attribution label and known AUMID enabling foreground action buttons without
# requiring system-wide AppUserModelId registry registration.
TOASTER_AUM_ID = "ScanSort"
_DEFAULT_AUM_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\cmd.exe"
# Bounded retention so WinRT activation callbacks survive garbage collection.
_RECENT_TOAST_LIMIT = 20

_backend = None
_backend_lock = threading.Lock()


def _file_uri(path: Path | str) -> str:
    """Return the ``file:`` URI of a local or network path.

    Unlike in ``Path.as_uri()``, non-ASCII characters stay as they are, because
    Windows reads their percent-encoded UTF-8 bytes as ANSI. The path is not
    resolved, which could wait for a network drive or fail.
    """
    text = Path(os.path.abspath(path)).as_posix()
    if not text.startswith("//"):  # a network path already names its server
        text = "///" + text.removeprefix("/")
    return "file:" + "".join(c if ord(c) > 127 else quote(c, safe="/:") for c in text)


class WindowsToastBackend:
    """Thin wrapper isolating every PyWinRT toast notification interaction."""

    def __init__(self) -> None:
        import winrt.windows.data.xml.dom as winrt_dom
        import winrt.windows.ui.notifications as winrt_notifications

        xml_doc_cls = getattr(winrt_dom, "XmlDocument", None)
        if xml_doc_cls is None:
            raise ImportError("winrt.windows.data.xml.dom.XmlDocument not found")

        manager_cls = getattr(winrt_notifications, "ToastNotificationManager", None)
        if manager_cls is None:
            raise ImportError(
                "winrt.windows.ui.notifications.ToastNotificationManager not found"
            )

        create_notifier = getattr(
            manager_cls,
            "create_toast_notifier_with_id",
            getattr(manager_cls, "create_toast_notifier", None),
        )
        if create_notifier is None:
            raise ImportError("ToastNotificationManager notifier factory not found")

        toast_cls = getattr(winrt_notifications, "ToastNotification", None)
        if toast_cls is None:
            raise ImportError(
                "winrt.windows.ui.notifications.ToastNotification not found"
            )

        self._notifier = create_notifier(_DEFAULT_AUM_ID)
        self._xml_document_cls = xml_doc_cls
        self._toast_notification_cls = toast_cls
        self._recent_toasts: deque[Any] = deque(maxlen=_RECENT_TOAST_LIMIT)

    def show(
        self,
        title: str,
        body: str,
        on_click: Callable[..., Any] | None = None,
        folder_path: Path | str | None = None,
        log_path: Path | str | None = None,
    ) -> None:
        # Windows opens both targets itself. A callback would work only while the
        # pop-up is on screen and this process is still running.
        actions_xml = ""
        if log_path is not None:
            actions_xml = (
                "<actions>"
                '<action content="View Logs" activationType="protocol" '
                f"arguments={quoteattr(_file_uri(log_path))}/>"
                "</actions>"
            )
        launch_attrs = ""
        if folder_path is not None:
            launch_attrs = (
                f' activationType="protocol" launch={quoteattr(_file_uri(folder_path))}'
            )

        toast_xml = (
            f'<toast useButtonStyle="true"{launch_attrs}>'
            "<visual>"
            '<binding template="ToastGeneric">'
            f"<text>{escape(title)}</text>"
            f"<text>{escape(body)}</text>"
            f'<text placement="attribution">{escape(TOASTER_AUM_ID)}</text>'
            "</binding>"
            "</visual>"
            f"{actions_xml}"
            "</toast>"
        )

        xml_doc = self._xml_document_cls()
        xml_doc.load_xml(toast_xml)
        toast = self._toast_notification_cls(xml_doc)

        if on_click is not None:
            toast.add_activated(lambda _sender=None, _args=None: on_click())

        self._recent_toasts.append(toast)
        self._notifier.show(toast)


def _get_backend() -> WindowsToastBackend:
    """Return the process-wide toast backend, building it on first use."""
    global _backend
    if _backend is None:
        with _backend_lock:
            if _backend is None:
                _backend = WindowsToastBackend()
    return _backend


def show_toast(
    title: str,
    body: str,
    on_click: Callable[..., Any] | None = None,
    folder_path: Path | str | None = None,
    log_path: Path | str | None = None,
) -> bool:
    """Display a Windows toast notification, never raising.

    Returns False when toasts are unsupported on this platform, the optional
    ``winrt`` backend is unavailable, or the display call fails.
    """
    if sys.platform != "win32":
        return False
    try:
        _get_backend().show(
            title,
            body,
            on_click=on_click,
            folder_path=folder_path,
            log_path=log_path,
        )
    except Exception as e:  # noqa: BLE001 - toasts must never raise
        logger.warning("Could not display toast notification: %s", e)
        return False
    return True
