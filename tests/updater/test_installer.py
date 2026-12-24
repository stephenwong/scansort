"""Unit tests for the installation swap, retry loop, and stale artifact cleanup."""

import errno
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import scansort.updater.installer as installer
from scansort import __version__
from scansort.updater.installer import (
    UpdateError,
    cleanup_stale_updates,
    replace_install_dir,
)


@pytest.fixture(autouse=True)
def _speed_up_installer_retries(monkeypatch):
    """Keep test execution instantaneous by reducing retry intervals."""
    monkeypatch.setattr(installer, "SWAP_RETRY_TIMEOUT", 0.05)
    monkeypatch.setattr(installer, "SWAP_RETRY_INTERVAL", 0.005)


def _make_tree(root: Path, name: str, marker: str) -> Path:
    tree = root / name
    tree.mkdir(parents=True)
    (tree / "ScanSort.exe").write_bytes(marker.encode("utf-8"))
    return tree


# ---------------------------------------------------------------------------
# Stale artifact cleanup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["ScanSort", "ScanSort [2.1]"])
def test_cleanup_stale_updates_removes_old_stages_and_backups(
    tmp_path: Path, name: str
):
    install_dir = _make_tree(tmp_path, name, "old")
    keep_dir = _make_tree(tmp_path, f"{name}.stage-{__version__}", "new")
    stale_dir = _make_tree(tmp_path, f"{name}.stage-0.1.0", "old")
    stale_helper = _make_tree(tmp_path, f"{name}.helper-0.1.0", "old")
    stale_old = _make_tree(tmp_path, f"{name}.old-123", "old")
    corrupt = tmp_path / f"{name}.stage-0.1.0-corrupt"
    corrupt.write_text("junk", encoding="utf-8")

    cleanup_stale_updates(install_dir, keep=keep_dir)

    assert keep_dir.exists()
    assert not stale_dir.exists()
    assert not stale_helper.exists()
    assert not stale_old.exists()
    assert not corrupt.exists()
    assert install_dir.exists()


def test_cleanup_stale_updates_tolerates_removal_errors(tmp_path: Path, monkeypatch):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    _make_tree(tmp_path, "ScanSort.stage-0.1.0", "old")
    monkeypatch.setattr(
        "scansort.updater.installer.shutil.rmtree",
        MagicMock(side_effect=OSError("locked")),
    )
    cleanup_stale_updates(install_dir)
    assert (tmp_path / "ScanSort.stage-0.1.0").exists()


def test_cleanup_stale_updates_skips_running_exe_dir(tmp_path: Path, monkeypatch):
    install_dir = _make_tree(tmp_path, "ScanSort", "installed")
    helper_dir = _make_tree(tmp_path, "ScanSort.helper-1.1.0", "running_helper")
    old_dir = _make_tree(tmp_path, "ScanSort.old-999", "stale_backup")

    monkeypatch.setattr("sys.executable", str(helper_dir / "ScanSort.exe"))
    cleanup_stale_updates(install_dir)

    assert helper_dir.exists()
    assert not old_dir.exists()


# ---------------------------------------------------------------------------
# Swap / replace_install_dir & transient lock retries
# ---------------------------------------------------------------------------


def test_replace_install_dir_swaps_trees_and_removes_backup(tmp_path: Path):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")

    replace_install_dir(install_dir, staged_dir)

    assert (install_dir / "ScanSort.exe").read_bytes() == b"new"
    assert not staged_dir.exists()
    assert not list(tmp_path.glob("ScanSort.old-*"))


def test_replace_install_dir_retries_and_recovers_from_transient_lock(
    tmp_path: Path, monkeypatch
):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    original_rename = Path.rename
    attempts = [0]

    def flaky_rename(self, target):
        if self == install_dir and attempts[0] < 2:
            attempts[0] += 1
            raise OSError(
                errno.EACCES,
                "The process cannot access the file because it is being used by another process",
            )
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", flaky_rename)

    replace_install_dir(install_dir, staged_dir, timeout=0.5, interval=0.01)

    assert attempts[0] == 2
    assert (install_dir / "ScanSort.exe").read_bytes() == b"new"
    assert not staged_dir.exists()


def test_replace_install_dir_handles_backup_dir_collision(tmp_path: Path):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")

    now_ts = int(time.time())
    colliding = tmp_path / f"ScanSort.old-{now_ts}"
    colliding.mkdir(parents=True)
    (colliding / "marker.txt").write_text("existing", encoding="utf-8")

    with patch("time.time", return_value=float(now_ts)):
        replace_install_dir(install_dir, staged_dir)

    assert (install_dir / "ScanSort.exe").read_bytes() == b"new"
    assert (colliding / "marker.txt").read_text(encoding="utf-8") == "existing"


def test_replace_install_dir_returns_the_users_files(tmp_path: Path):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    scan = install_dir / "Inbox" / "scan.pdf"
    scan.parent.mkdir()
    scan.write_bytes(b"waiting scan")
    tessdata = Path("_internal") / "tesseract" / "tessdata"
    for root, languages in ((install_dir, ("eng", "deu")), (staged_dir, ("eng",))):
        (root / tessdata).mkdir(parents=True)
        for language in languages:
            (root / tessdata / f"{language}.traineddata").write_text(root.name)
    (install_dir / "_internal" / "removed_module.pyd").write_bytes(b"old")

    replace_install_dir(install_dir, staged_dir)

    assert (install_dir / "ScanSort.exe").read_bytes() == b"new"
    assert scan.read_bytes() == b"waiting scan"
    installed = install_dir / tessdata
    assert (installed / "deu.traineddata").read_text() == install_dir.name
    assert (installed / "eng.traineddata").read_text() == staged_dir.name
    assert not (install_dir / "_internal" / "removed_module.pyd").exists()
    assert [entry.name for entry in tmp_path.iterdir()] == ["ScanSort"]


@pytest.mark.parametrize(
    "user_file",
    ["Inbox/scan.pdf", "_internal/tesseract/tessdata/deu.traineddata"],
)
def test_users_files_that_stay_locked_survive_the_cleanup(
    tmp_path: Path, monkeypatch, user_file: str
):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    locked = install_dir / user_file
    locked.parent.mkdir(parents=True)
    locked.write_bytes(b"mine")
    original_rename = Path.rename

    def locked_rename(self, target):
        if self.name in ("Inbox", "deu.traineddata"):
            raise OSError(errno.EACCES, "file in use")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", locked_rename)

    replace_install_dir(install_dir, staged_dir)
    cleanup_stale_updates(install_dir)

    assert (install_dir / "ScanSort.exe").read_bytes() == b"new"
    (backup_dir,) = tmp_path.glob("ScanSort.old-*")
    assert (backup_dir / user_file).read_bytes() == b"mine"


def test_users_files_survive_when_the_new_install_already_has_the_folder(
    tmp_path: Path,
):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    (install_dir / "Inbox").mkdir()
    (install_dir / "Inbox" / "scan.pdf").write_bytes(b"waiting scan")
    # The state after a scan program created its folder again right after the swap.
    (staged_dir / "Inbox").mkdir()

    replace_install_dir(install_dir, staged_dir)
    cleanup_stale_updates(install_dir)

    (backup_dir,) = tmp_path.glob("ScanSort.old-*")
    assert (backup_dir / "Inbox" / "scan.pdf").read_bytes() == b"waiting scan"


def test_replace_install_dir_keeps_install_while_staged_files_are_locked(
    tmp_path: Path, monkeypatch
):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    original_rename = Path.rename
    install_present: list[bool] = []

    def flaky_rename(self, target):
        if self == staged_dir and len(install_present) < 3:
            install_present.append((install_dir / "ScanSort.exe").is_file())
            raise OSError(errno.EACCES, "file in use")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", flaky_rename)

    replace_install_dir(install_dir, staged_dir, timeout=0.5, interval=0.001)

    assert install_present == [True, True, True]
    assert (install_dir / "ScanSort.exe").read_bytes() == b"new"


def test_replace_install_dir_leaves_install_alone_when_staged_tree_stays_locked(
    tmp_path: Path, monkeypatch
):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    renamed: list[Path] = []

    def locked_rename(self, target):
        renamed.append(self)
        raise OSError(errno.EACCES, "file in use")

    monkeypatch.setattr(Path, "rename", locked_rename)

    with pytest.raises(UpdateError, match="prepare the staged update"):
        replace_install_dir(install_dir, staged_dir)
    assert set(renamed) == {staged_dir}
    assert (install_dir / "ScanSort.exe").read_bytes() == b"old"


def test_replace_install_dir_rolls_back_when_swap_fails(tmp_path: Path, monkeypatch):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    ready_dir = tmp_path / f"ScanSort.stage-{__version__}-ready"
    original_rename = Path.rename

    def failing_rename(self, target):
        if self == ready_dir:
            raise OSError(5, "access denied")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", failing_rename)

    with pytest.raises(UpdateError, match="restored"):
        replace_install_dir(install_dir, staged_dir)
    assert (install_dir / "ScanSort.exe").read_bytes() == b"old"
    assert ready_dir.exists()


def test_replace_install_dir_reports_unrecoverable_rollback(
    tmp_path: Path, monkeypatch
):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    ready_dir = tmp_path / f"ScanSort.stage-{__version__}-ready"
    original_rename = Path.rename

    def failing_rename(self, target):
        if self == ready_dir or "ScanSort.old-" in str(self):
            raise OSError(5, "access denied")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", failing_rename)

    with pytest.raises(UpdateError, match="preserved at"):
        replace_install_dir(install_dir, staged_dir)


def test_replace_install_dir_tolerates_backup_removal_failure(
    tmp_path: Path, monkeypatch
):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")

    def locked_rmtree(path, ignore_errors=False):
        raise OSError(32, "file in use")

    monkeypatch.setattr("scansort.updater.installer.shutil.rmtree", locked_rmtree)

    replace_install_dir(install_dir, staged_dir)
    assert (install_dir / "ScanSort.exe").read_bytes() == b"new"
    assert len(list(tmp_path.glob("ScanSort.old-*"))) == 1


def test_replace_install_dir_validates_both_trees(tmp_path: Path):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    empty_staged = tmp_path / f"ScanSort.stage-{__version__}-empty"
    empty_staged.mkdir()
    with pytest.raises(UpdateError, match="ScanSort.exe"):
        replace_install_dir(install_dir, empty_staged)

    broken_install = tmp_path / "Broken"
    broken_install.mkdir()
    good_staged = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    with pytest.raises(UpdateError, match="ScanSort.exe"):
        replace_install_dir(broken_install, good_staged)


def test_replace_install_dir_reports_when_install_cannot_be_moved_aside(
    tmp_path: Path, monkeypatch
):
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    staged_dir = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "new")
    original_rename = Path.rename

    def denied_rename(self, target):
        if self == install_dir:
            raise OSError(32, "file in use")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", denied_rename)
    with pytest.raises(UpdateError, match="aside"):
        replace_install_dir(install_dir, staged_dir)
    assert (install_dir / "ScanSort.exe").read_bytes() == b"old"
    assert (tmp_path / f"ScanSort.stage-{__version__}-ready").exists()


def test_rename_dir_with_retry_raises_permanent_error_immediately(tmp_path: Path):
    import errno

    from scansort.updater.installer import _rename_dir_with_retry

    src = tmp_path / "src"
    src.mkdir()
    dst = tmp_path / "dst"

    with (
        patch("pathlib.Path.rename", side_effect=OSError(errno.EXDEV, "cross-device")),
        pytest.raises(OSError),
    ):
        _rename_dir_with_retry(src, dst, timeout=5.0, interval=0.5)
