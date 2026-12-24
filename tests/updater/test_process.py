"""Unit tests for process waiting, detached spawning, and self-update execution."""

import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

import scansort.updater.process as proc
from scansort import __version__
from scansort.updater.installer import UpdateError
from scansort.updater.process import (
    launch_installed_app,
    perform_self_update,
    spawn_update_helper,
    wait_for_process_exit,
)


def _make_tree(root: Path, name: str, marker: str) -> Path:
    tree = root / name
    tree.mkdir(parents=True)
    (tree / "ScanSort.exe").write_bytes(marker.encode("utf-8"))
    return tree


@pytest.fixture(autouse=True)
def _speed_up_wait_poll_interval(monkeypatch):
    monkeypatch.setattr(proc, "WAIT_POLL_INTERVAL", 0.001)


@pytest.fixture
def relaunch(monkeypatch) -> MagicMock:
    """Record starts of the installed app instead of launching it."""
    launch = MagicMock()
    monkeypatch.setattr(proc, "launch_installed_app", launch)
    monkeypatch.setattr(proc, "show_toast", MagicMock())
    monkeypatch.setattr(proc, "RESTART_GUARD_SECONDS", 0)
    return launch


@contextmanager
def _held_guard(lock_path: Path):
    """Stand in for an instance lock that another ScanSort holds."""
    yield False


def test_wait_for_process_exit_posix_live_and_exited(tmp_path: Path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("Uses POSIX process semantics")
    monkeypatch.setattr("scansort.updater.process.WAIT_POLL_INTERVAL", 0.001)
    # Simulate a running pid that transitions to exited
    state = {"alive": True}

    def fake_kill(pid, sig):
        if not state["alive"]:
            raise ProcessLookupError()

    monkeypatch.setattr("scansort.updater.process.os.kill", fake_kill)
    assert wait_for_process_exit(1234, timeout=0.01) is False
    state["alive"] = False
    assert wait_for_process_exit(1234, timeout=0.05) is True


def test_wait_for_process_exit_posix_missing_pid(tmp_path: Path):
    if sys.platform == "win32":
        pytest.skip("Uses POSIX process semantics")
    assert wait_for_process_exit(2**31 - 2, timeout=0.0) is True


def test_wait_for_process_exit_posix_continues_on_permission_error(
    tmp_path: Path, monkeypatch
):
    if sys.platform == "win32":
        pytest.skip("Uses POSIX process semantics")

    def denied_kill(pid, sig):
        raise PermissionError("exists but not ours")

    monkeypatch.setattr("scansort.updater.process.os.kill", denied_kill)
    assert wait_for_process_exit(2**31 - 2, timeout=0.0) is False


def test_wait_windows_process_exited_handle(monkeypatch):
    fake_ctypes = MagicMock()
    fake_kernel32 = fake_ctypes.WinDLL.return_value
    fake_kernel32.OpenProcess.return_value = 7
    fake_kernel32.WaitForSingleObject.return_value = 0
    monkeypatch.setattr("scansort.updater.process.ctypes", fake_ctypes)

    assert proc._wait_windows_process(1234, timeout=10.0) is True
    fake_kernel32.WaitForSingleObject.assert_called_once()
    fake_kernel32.CloseHandle.assert_called_once_with(7)


def test_wait_windows_process_open_failure_means_exited(monkeypatch):
    fake_ctypes = MagicMock()
    fake_kernel32 = fake_ctypes.WinDLL.return_value
    fake_kernel32.OpenProcess.return_value = 0
    fake_ctypes.get_last_error.return_value = 87  # ERROR_INVALID_PARAMETER
    monkeypatch.setattr("scansort.updater.process.ctypes", fake_ctypes)

    assert proc._wait_windows_process(9999, timeout=1.0) is True
    fake_kernel32.WaitForSingleObject.assert_not_called()


def test_wait_windows_process_polls_through_access_denied(monkeypatch):
    fake_ctypes = MagicMock()
    fake_kernel32 = fake_ctypes.WinDLL.return_value
    fake_kernel32.OpenProcess.return_value = 0
    fake_ctypes.get_last_error.side_effect = [5, 87]
    monkeypatch.setattr("scansort.updater.process.ctypes", fake_ctypes)

    assert proc._wait_windows_process(1234, timeout=2.0) is True
    assert fake_kernel32.OpenProcess.call_count == 2


def test_wait_windows_process_access_denied_timeout(monkeypatch):
    fake_ctypes = MagicMock()
    fake_kernel32 = fake_ctypes.WinDLL.return_value
    fake_kernel32.OpenProcess.return_value = 0
    fake_ctypes.get_last_error.return_value = 5  # Persistently ERROR_ACCESS_DENIED
    monkeypatch.setattr("scansort.updater.process.ctypes", fake_ctypes)

    assert proc._wait_windows_process(1234, timeout=0.01) is False


def test_wait_windows_process_timeout(monkeypatch):
    fake_ctypes = MagicMock()
    fake_kernel32 = fake_ctypes.WinDLL.return_value
    fake_kernel32.OpenProcess.return_value = 7
    fake_kernel32.WaitForSingleObject.return_value = 258  # WAIT_TIMEOUT
    monkeypatch.setattr("scansort.updater.process.ctypes", fake_ctypes)

    assert proc._wait_windows_process(1234, timeout=0.5) is False


def test_spawn_update_helper_windows_uses_detached_flags_and_cwd(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr("sys.platform", "win32")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    helper_dir = tmp_path / f"ScanSort.helper-{__version__}"

    with patch("scansort.updater.process.subprocess.Popen") as mock_popen:
        spawn_update_helper(install_dir, staged_dir, __version__, parent_pid=4321)

    assert helper_dir.is_dir()
    assert (helper_dir / "ScanSort.exe").read_bytes() == b"new"

    argv, kwargs = mock_popen.call_args
    assert argv[0] == [
        str(helper_dir / "ScanSort.exe"),
        "--self-update",
        "4321",
        str(install_dir),
        str(staged_dir),
        __version__,
    ]
    assert kwargs["creationflags"] == (0x00000008 | 0x08000000)
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["cwd"] == str(install_dir.parent)


def test_spawn_update_helper_posix_no_creationflags(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    helper_dir = tmp_path / f"ScanSort.helper-{__version__}"

    with patch("scansort.updater.process.subprocess.Popen") as mock_popen:
        spawn_update_helper(install_dir, staged_dir, __version__, parent_pid=1)

    assert helper_dir.is_dir()
    argv, kwargs = mock_popen.call_args
    assert argv[0][0] == str(helper_dir / "ScanSort.exe")
    assert "creationflags" not in kwargs
    assert kwargs["cwd"] == str(install_dir.parent)


def test_spawn_update_helper_missing_exe_raises(tmp_path: Path):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    empty = tmp_path / f"ScanSort.stage-{__version__}"
    empty.mkdir()
    with pytest.raises(
        UpdateError, match="Staged update does not contain ScanSort.exe"
    ):
        spawn_update_helper(install_dir, empty, __version__, parent_pid=1)


def test_spawn_update_helper_cleans_preexisting_helper_dir(tmp_path: Path):
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    helper_dir = _make_tree(tmp_path, f"ScanSort.helper-{__version__}", "old_helper")

    with patch("scansort.updater.process.subprocess.Popen"):
        spawn_update_helper(install_dir, staged_dir, __version__, parent_pid=1)

    assert (helper_dir / "ScanSort.exe").read_bytes() == b"new"


def test_spawn_update_helper_missing_helper_exe_raises(tmp_path: Path, monkeypatch):
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    install_dir = _make_tree(tmp_path, "ScanSort", "old")

    def bad_copytree(src, dst):
        Path(dst).mkdir(parents=True, exist_ok=True)
        # copy without ScanSort.exe

    monkeypatch.setattr("scansort.updater.process.shutil.copytree", bad_copytree)
    with pytest.raises(
        UpdateError, match="Prepared helper directory does not contain ScanSort.exe"
    ):
        spawn_update_helper(install_dir, staged_dir, __version__, parent_pid=1)


def test_spawn_update_helper_copytree_failure_raises(tmp_path: Path, monkeypatch):
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    with (
        patch(
            "scansort.updater.process.shutil.copytree",
            side_effect=OSError(13, "denied"),
        ),
        pytest.raises(
            UpdateError, match="Could not prepare self-update helper directory"
        ),
    ):
        spawn_update_helper(install_dir, staged_dir, __version__, parent_pid=1)


def test_spawn_update_helper_popen_failure_raises(tmp_path: Path, monkeypatch):
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    with (
        patch(
            "scansort.updater.process.subprocess.Popen",
            side_effect=OSError(13, "denied"),
        ) as mock_popen,
        pytest.raises(UpdateError, match="Could not launch helper process"),
    ):
        spawn_update_helper(install_dir, staged_dir, __version__, parent_pid=1)
    mock_popen.assert_called_once()


def test_launch_installed_app_defaults_to_watch_minimized(tmp_path: Path, monkeypatch):
    install_dir = _make_tree(tmp_path, "ScanSort", "new")
    with patch("scansort.updater.process.subprocess.Popen") as mock_popen:
        launch_installed_app(install_dir)
    argv, kwargs = mock_popen.call_args
    assert argv[0] == [str(install_dir / "ScanSort.exe"), "watch", "--minimized"]
    assert kwargs["stdout"] == subprocess.DEVNULL


def test_launch_installed_app_custom_args_and_failure(tmp_path: Path, monkeypatch):
    install_dir = _make_tree(tmp_path, "ScanSort", "new")
    with patch("scansort.updater.process.subprocess.Popen") as mock_popen:
        launch_installed_app(install_dir, args=["--help"])
    argv, _ = mock_popen.call_args
    assert argv[0] == [str(install_dir / "ScanSort.exe"), "--help"]

    with (
        patch(
            "scansort.updater.process.subprocess.Popen",
            side_effect=OSError("cannot start"),
        ),
        pytest.raises(UpdateError, match="Could not launch helper process"),
    ):
        launch_installed_app(install_dir)


def test_launch_installed_app_requires_executable(tmp_path: Path):
    install_dir = tmp_path / "ScanSort"
    install_dir.mkdir()
    with pytest.raises(UpdateError, match="Installed ScanSort.exe not found"):
        launch_installed_app(install_dir)


def test_wait_for_process_exit_selects_windows_waiter(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    fake_waiter = MagicMock(return_value=True)
    monkeypatch.setattr("scansort.updater.process._wait_windows_process", fake_waiter)
    assert wait_for_process_exit(99, timeout=1.0) is True
    fake_waiter.assert_called_once_with(99, 1.0)


# ---------------------------------------------------------------------------
# perform_self_update orchestration
# ---------------------------------------------------------------------------


def test_perform_self_update_requires_frozen_windows_build(
    tmp_path: Path, relaunch: MagicMock
):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    assert perform_self_update(1, install_dir, tmp_path, __version__) == 1
    relaunch.assert_not_called()


@patch.dict("sys.modules", {"msvcrt": MagicMock()})
def test_perform_self_update_full_success(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        "scansort.updater.process.wait_for_process_exit", lambda pid, timeout=60.0: True
    )
    monkeypatch.setattr("scansort.updater.process.launch_installed_app", MagicMock())
    mock_chdir = MagicMock()
    monkeypatch.setattr("os.chdir", mock_chdir)

    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    app_dir = tmp_path / "appdata"

    code = perform_self_update(
        1234, install_dir, staged_dir, __version__, app_dir=app_dir
    )

    assert code == 0
    assert (install_dir / "ScanSort.exe").read_bytes() == b"new"
    state = json.loads((app_dir / "update_state.json").read_text(encoding="utf-8"))
    assert state["applied_version"] == __version__
    assert state["just_installed"] is True
    proc.launch_installed_app.assert_called_once_with(install_dir)
    mock_chdir.assert_called_with(install_dir.parent)
    monkeypatch.delattr(sys, "frozen", raising=False)


@patch.dict("sys.modules", {"msvcrt": MagicMock()})
def test_perform_self_update_without_relaunch(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        "scansort.updater.process.wait_for_process_exit", lambda pid, timeout=60.0: True
    )
    monkeypatch.setattr("scansort.updater.process.launch_installed_app", MagicMock())
    monkeypatch.setattr("os.chdir", MagicMock())

    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    app_dir = tmp_path / "appdata"

    code = perform_self_update(
        1234, install_dir, staged_dir, __version__, app_dir=app_dir, relaunch=False
    )

    assert code == 0
    assert (install_dir / "ScanSort.exe").read_bytes() == b"new"
    proc.launch_installed_app.assert_not_called()
    monkeypatch.delattr(sys, "frozen", raising=False)


@patch.dict("sys.modules", {"msvcrt": MagicMock()})
def test_perform_self_update_validates_staged_and_install(
    tmp_path: Path, monkeypatch, relaunch: MagicMock
):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr("os.chdir", MagicMock())
    events = MagicMock()
    events.wait.return_value = True
    events.attach_mock(relaunch, "relaunch")
    monkeypatch.setattr(proc, "wait_for_process_exit", events.wait)
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    empty = tmp_path / f"ScanSort.stage-{__version__}"
    empty.mkdir()
    app_dir = tmp_path / "appdata"

    code = perform_self_update(1, install_dir, empty, __version__, app_dir=app_dir)
    assert code == 1
    # The old process must be gone first; it still holds the instance lock.
    assert events.mock_calls == [call.wait(1), call.relaunch(install_dir)]
    code = perform_self_update(1, empty, install_dir, __version__, app_dir=app_dir)
    assert code == 1
    monkeypatch.delattr(sys, "frozen", raising=False)


@patch.dict("sys.modules", {"msvcrt": MagicMock()})
@pytest.mark.parametrize(
    ("guard_held", "exit_code", "running_build"),
    [(True, 1, b"old"), (False, 0, b"new")],
)
def test_perform_self_update_lets_the_instance_lock_decide_after_a_timeout(
    tmp_path: Path,
    monkeypatch,
    relaunch: MagicMock,
    guard_held: bool,
    exit_code: int,
    running_build: bytes,
):
    """A PID that still exists may belong to another program by now."""
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr("os.chdir", MagicMock())
    monkeypatch.setattr(
        "scansort.updater.process.wait_for_process_exit",
        lambda pid, timeout=60.0: False,
    )
    if guard_held:
        monkeypatch.setattr("scansort.updater.process.instance_guard", _held_guard)
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")

    code = perform_self_update(
        1, install_dir, staged_dir, __version__, app_dir=tmp_path / "appdata"
    )

    assert code == exit_code
    assert (install_dir / "ScanSort.exe").read_bytes() == running_build
    relaunch.assert_called_once_with(install_dir)
    monkeypatch.delattr(sys, "frozen", raising=False)


@patch.dict("sys.modules", {"msvcrt": MagicMock()})
def test_perform_self_update_defers_when_another_instance_runs(
    tmp_path: Path, monkeypatch, relaunch: MagicMock
):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr("os.chdir", MagicMock())
    monkeypatch.setattr(
        "scansort.updater.process.wait_for_process_exit", lambda pid, timeout=60.0: True
    )
    monkeypatch.setattr("scansort.updater.process.instance_guard", _held_guard)
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")

    code = perform_self_update(
        1, install_dir, staged_dir, __version__, app_dir=tmp_path / "appdata"
    )

    assert code == 1
    assert (install_dir / "ScanSort.exe").read_bytes() == b"old"
    assert staged_dir.exists()
    monkeypatch.delattr(sys, "frozen", raising=False)


@patch.dict("sys.modules", {"msvcrt": MagicMock()})
def test_perform_self_update_tolerates_chdir_oserror(
    tmp_path: Path, monkeypatch, relaunch: MagicMock
):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr("os.chdir", MagicMock(side_effect=OSError("permission denied")))
    monkeypatch.setattr(proc, "wait_for_process_exit", lambda pid: True)
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    empty = tmp_path / f"ScanSort.stage-{__version__}"
    empty.mkdir()

    # Even if chdir fails, perform_self_update continues its checks gracefully
    code = perform_self_update(
        1, install_dir, empty, __version__, app_dir=tmp_path / "appdata"
    )
    assert code == 1
    monkeypatch.delattr(sys, "frozen", raising=False)


@patch.dict("sys.modules", {"msvcrt": MagicMock()})
def test_perform_self_update_returns_1_on_lock_oserror(
    tmp_path: Path, monkeypatch, relaunch: MagicMock
):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        "scansort.updater.process.wait_for_process_exit", lambda pid, timeout=60.0: True
    )
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    app_dir = tmp_path / "appdata"

    monkeypatch.setattr(
        "scansort.updater.process.interprocess_file_lock",
        MagicMock(side_effect=OSError("lock denied")),
    )

    code = perform_self_update(
        1234, install_dir, staged_dir, __version__, app_dir=app_dir
    )
    assert code == 1
    relaunch.assert_called_once_with(install_dir)
    monkeypatch.delattr(sys, "frozen", raising=False)


@patch.dict("sys.modules", {"msvcrt": MagicMock()})
def test_perform_self_update_relaunch_failure_still_reports_success(
    tmp_path: Path, monkeypatch, relaunch: MagicMock
):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        "scansort.updater.process.wait_for_process_exit", lambda pid, timeout=60.0: True
    )
    relaunch.side_effect = UpdateError("cannot spawn")
    monkeypatch.setattr("os.chdir", MagicMock())

    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    app_dir = tmp_path / "appdata"

    code = perform_self_update(
        1234, install_dir, staged_dir, __version__, app_dir=app_dir
    )
    assert code == 0
    assert (install_dir / "ScanSort.exe").read_bytes() == b"new"
    # Nothing else tells the user that no ScanSort runs any more.
    proc.show_toast.assert_called_once()
    assert "could not be started" in proc.show_toast.call_args.args[1]
    monkeypatch.delattr(sys, "frozen", raising=False)


@patch.dict("sys.modules", {"msvcrt": MagicMock()})
@pytest.mark.parametrize("start_works", [True, False])
def test_perform_self_update_starts_the_old_build_after_a_failed_swap(
    tmp_path: Path, monkeypatch, relaunch: MagicMock, caplog, start_works: bool
):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr("os.chdir", MagicMock())
    monkeypatch.setattr(
        "scansort.updater.process.wait_for_process_exit", lambda pid, timeout=60.0: True
    )
    monkeypatch.setattr(
        "scansort.updater.process.replace_install_dir",
        MagicMock(side_effect=UpdateError("folder in use")),
    )
    if not start_works:
        relaunch.side_effect = UpdateError("blocked")
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")

    code = perform_self_update(
        1, install_dir, staged_dir, __version__, app_dir=tmp_path / "appdata"
    )

    assert code == 1
    relaunch.assert_called_once_with(install_dir)
    assert "folder in use" in caplog.text
    assert ("Could not start ScanSort again: blocked" in caplog.text) is not start_works
    proc.show_toast.assert_called_once()
    title, message = proc.show_toast.call_args.args
    assert title == "ScanSort update failed"
    # Nothing else tells the user that no ScanSort runs any more.
    assert ("could not be started again" in message) is not start_works
    assert ("The current version keeps running" in message) is start_works


@patch.dict("sys.modules", {"msvcrt": MagicMock()})
@pytest.mark.parametrize("attempt_recorded", [True, False])
def test_failed_self_update_cannot_repeat_in_an_endless_loop(
    tmp_path: Path, monkeypatch, relaunch: MagicMock, attempt_recorded: bool
):
    """ScanSort 2.1.0 and older do not record that they handed an update off."""
    from scansort.updater.state import record_update_attempt

    held: list[Path] = []
    waits: list[tuple[float, list[Path]]] = []
    app_dir = tmp_path / "appdata"
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    if attempt_recorded:
        record_update_attempt(app_dir / "update_state.json", "9.0.0")

    @contextmanager
    def recording_guard(lock_path: Path):
        held.append(lock_path)
        try:
            yield lock_path.name == "update.lock"
        finally:
            held.remove(lock_path)

    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr("os.chdir", MagicMock())
    monkeypatch.setattr(proc, "wait_for_process_exit", lambda pid: True)
    monkeypatch.setattr(proc, "instance_guard", recording_guard)
    monkeypatch.setattr(proc, "RESTART_GUARD_SECONDS", 60)
    monkeypatch.setattr(
        proc.time, "sleep", lambda seconds: waits.append((seconds, list(held)))
    )
    staged_dir = _make_tree(tmp_path, "ScanSort.stage-9.0.0", "new")
    held_at_start: list[list[Path]] = []
    relaunch.side_effect = lambda install_dir: held_at_start.append(list(held))

    code = perform_self_update(1, install_dir, staged_dir, "9.0.0", app_dir=app_dir)

    assert code == 1
    if attempt_recorded:
        # The old build skips the version itself and says so.
        assert held_at_start == [[]]
        assert waits == []
        proc.show_toast.assert_not_called()
    else:
        locks = [app_dir / "update.lock", tmp_path / "ScanSort.lock" / "update.lock"]
        assert held_at_start == [locks]
        assert waits == [(60, locks)]
        proc.show_toast.assert_called_once()
    assert held == []


def test_wait_windows_process_keeps_polling_on_wait_failed(monkeypatch):
    """F58: WAIT_FAILED is transient, not a timeout."""
    fake_ctypes = MagicMock()
    fake_kernel32 = fake_ctypes.WinDLL.return_value
    fake_kernel32.OpenProcess.return_value = 7
    # WAIT_FAILED then WAIT_OBJECT_0.
    fake_kernel32.WaitForSingleObject.side_effect = [0xFFFFFFFF, 0]
    monkeypatch.setattr("scansort.updater.process.ctypes", fake_ctypes)

    assert proc._wait_windows_process(1234, timeout=2.0) is True
    assert fake_kernel32.WaitForSingleObject.call_count == 2
