"""Shared pytest fixtures and test configurations for ScanSort test suite."""

import io
import logging
import os
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pypdf import PdfWriter


@pytest.fixture(autouse=True)
def _isolate_root_logging(monkeypatch):
    """Keep file logging hermetic during the test session.

    ``main_cli`` attaches a rotating file handler in the real app data
    directory; neutralize that for every test (individual tests re-enable it
    against ``tmp_path`` directories) and detach any handler a test attaches
    to the root logger afterwards.
    """
    import scansort.__main__ as cli_module
    import scansort.cli.root as cli_root

    root = logging.getLogger()
    initial_handlers = list(root.handlers)
    initial_level = root.level
    monkeypatch.setattr(
        cli_module, "configure_file_logging", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        cli_root, "configure_file_logging", lambda *args, **kwargs: None
    )
    yield
    for handler in list(root.handlers):
        if handler not in initial_handlers:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(initial_level)


@pytest.fixture(autouse=True)
def _isolate_user_state(monkeypatch, tmp_path_factory):
    """Keep every test away from the developer's files, vault, and registry."""
    # The Tk tests still need the credentials of the developer's X display.
    xauthority = Path.home() / ".Xauthority"
    if "XAUTHORITY" not in os.environ and xauthority.exists():
        monkeypatch.setenv("XAUTHORITY", str(xauthority))
    home = str(tmp_path_factory.mktemp("home"))
    for name in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(name, home)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    # Windows ignores the variables above when it is asked for this folder.
    monkeypatch.setattr("scansort.core.config._windows_documents_folder", lambda: None)

    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(f"keyring.{name}", lambda *args: None)

    registry = MagicMock()
    registry.OpenKey.side_effect = FileNotFoundError
    monkeypatch.setattr("scansort.platform.autorun._winreg", registry)
    monkeypatch.setattr("scansort.platform.context_menu._winreg", registry)


class FakeRegistry:
    """In-memory stand-in for the current user's part of ``winreg``."""

    HKEY_CURRENT_USER, REG_SZ, KEY_READ, KEY_SET_VALUE = "HKCU", 1, 1, 2

    def __init__(self) -> None:
        self.keys: dict[str, dict] = {}
        self.written: list[tuple[str, str]] = []

    def OpenKey(self, hive, path, reserved=0, access=0):
        if path not in self.keys:
            raise FileNotFoundError(path)
        return nullcontext(path)

    def CreateKeyEx(self, hive, path, reserved=0, access=0):
        self.keys.setdefault(path, {})
        return nullcontext(path)

    CreateKey = CreateKeyEx

    def QueryValueEx(self, key, name):
        if name not in self.keys[key]:
            raise FileNotFoundError(name)
        return self.keys[key][name], self.REG_SZ

    def SetValueEx(self, key, name, reserved, kind, value) -> None:
        self.keys[key][name] = value
        self.written.append((key, name))

    def DeleteValue(self, key, name) -> None:
        if self.keys[key].pop(name, None) is None:
            raise FileNotFoundError(name)


@pytest.fixture
def fake_registry(monkeypatch, _isolate_user_state) -> FakeRegistry:
    """Simulate Windows with an empty registry."""
    registry = FakeRegistry()
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr("scansort.platform.autorun._winreg", registry)
    monkeypatch.setattr("scansort.platform.context_menu._winreg", registry)
    return registry


class _HermeticTrayIcon:
    """Hermetic replacement for pystray.Icon in test environments.

    Prevents connecting to the host X11/Win32 display server, spawning
    unmanaged non-daemon threads, and encountering socket errors during
    garbage collection.
    """

    def __init__(
        self, name: str, icon=None, title: str | None = None, menu=None
    ) -> None:
        self.name = name
        self.icon = icon
        self.title = title
        self.menu = menu
        self.visible = False
        self._running = False

    def run(self, setup=None) -> None:
        self._running = True
        if setup:
            setup(self)

    def run_detached(self, setup=None) -> None:
        self.run(setup=setup)

    def stop(self) -> None:
        self._running = False

    def update_menu(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _isolate_pystray(monkeypatch):
    """Keep pystray system tray hermetic across tests."""
    # The X11 backend opens the display as soon as it is imported.
    monkeypatch.setenv("PYSTRAY_BACKEND", "dummy")
    import pystray

    monkeypatch.setattr(pystray, "Icon", _HermeticTrayIcon)


@pytest.fixture
def minimal_pdf_bytes() -> bytes:
    """Return raw bytes of a valid minimal single-page PDF."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest.fixture
def minimal_pdf(tmp_path: Path, minimal_pdf_bytes: bytes) -> Path:
    """Create a temporary valid single-page PDF file."""
    pdf_path = tmp_path / "minimal.pdf"
    pdf_path.write_bytes(minimal_pdf_bytes)
    return pdf_path


@pytest.fixture(scope="session")
def sample_jpeg_bytes() -> bytes:
    """Return raw bytes of a minimal valid 10x10 JPEG."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (10, 10), color="white").save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def sample_jpeg(tmp_path: Path, sample_jpeg_bytes: bytes) -> Path:
    """Create a temporary valid JPEG image file."""
    jpeg_path = tmp_path / "sample.jpg"
    jpeg_path.write_bytes(sample_jpeg_bytes)
    return jpeg_path


@pytest.fixture
def make_install_tree():
    """Factory fixture to create an install or staged directory tree with ScanSort.exe."""

    def _factory(
        root: Path, name: str = "ScanSort", marker: str = "exe-marker"
    ) -> Path:
        tree = root / name
        tree.mkdir(parents=True, exist_ok=True)
        (tree / "ScanSort.exe").write_bytes(marker.encode("utf-8"))
        return tree

    return _factory


@pytest.fixture
def sample_release_info():
    """Factory fixture to create a valid ReleaseInfo object."""
    from scansort import __version__
    from scansort.updater.feed import ReleaseInfo

    tag = f"v{__version__}"
    asset = f"ScanSort-{tag}-windows-x64.zip"
    return ReleaseInfo(
        version=__version__,
        tag_name=tag,
        asset_name=asset,
        download_url=f"https://example.com/{asset}",
        size_bytes=1024,
        sha256="a" * 64,
        published_at=None,
    )
