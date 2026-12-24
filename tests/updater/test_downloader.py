"""Unit tests for the release download, verification, and staging engine."""

import hashlib
import io
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from scansort import __version__
from scansort.updater.downloader import (
    download_and_stage,
    download_release,
    extract_bundle,
)
from scansort.updater.feed import (
    WINDOWS_ASSET_PREFIX,
    WINDOWS_ASSET_SUFFIX,
    ReleaseInfo,
)
from scansort.updater.installer import UpdateError

WINDOWS_ZIP = f"{WINDOWS_ASSET_PREFIX}v{__version__}{WINDOWS_ASSET_SUFFIX}"


class _BytesResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _fake_urlopen(payload: bytes):
    def opener(request, timeout=None):
        return _BytesResponse(payload)

    return opener


def _release_zip_bytes(marker: bytes = b"new-exe") -> bytes:
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for arcname, data in [
            ("ScanSort.exe", marker),
            ("_internal/module.py", b"print('x')\n"),
            ("emptydir/", b""),
        ]:
            zinfo = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
            archive.writestr(zinfo, data)
    return buffer.getvalue()


def _make_tree(root: Path, name: str, marker: str) -> Path:
    tree = root / name
    tree.mkdir(parents=True)
    (tree / "ScanSort.exe").write_bytes(marker.encode("utf-8"))
    return tree


def _stage_info(tmp_path: Path, marker: bytes = b"new-exe") -> ReleaseInfo:
    data = _release_zip_bytes(marker)
    return ReleaseInfo(
        version=__version__,
        tag_name=f"v{__version__}",
        asset_name=WINDOWS_ZIP,
        download_url=f"https://example.com/{WINDOWS_ZIP}",
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        published_at=None,
    )


def test_download_release_streams_bytes_and_verifies_size(tmp_path: Path):
    data = _release_zip_bytes()
    info = ReleaseInfo(
        version=__version__,
        tag_name=f"v{__version__}",
        asset_name=WINDOWS_ZIP,
        download_url="https://example.com/a.zip",
        size_bytes=len(data),
        sha256=None,
        published_at=None,
    )
    dest = tmp_path / "dl.zip"
    download_release(info, dest, opener=_fake_urlopen(data))
    assert dest.read_bytes() == data


def test_download_release_rejects_size_mismatch(tmp_path: Path):
    info = ReleaseInfo(
        version=__version__,
        tag_name=f"v{__version__}",
        asset_name=WINDOWS_ZIP,
        download_url="https://example.com/a.zip",
        size_bytes=9999,
        sha256=None,
        published_at=None,
    )
    dest = tmp_path / "dl.zip"
    with pytest.raises(UpdateError, match="size mismatch"):
        download_release(info, dest, opener=_fake_urlopen(b"short"))
    assert not dest.exists()


def test_download_release_rejects_checksum_mismatch(tmp_path: Path):
    info = ReleaseInfo(
        version=__version__,
        tag_name=f"v{__version__}",
        asset_name=WINDOWS_ZIP,
        download_url="https://example.com/a.zip",
        size_bytes=None,
        sha256="0" * 64,
        published_at=None,
    )
    dest = tmp_path / "dl.zip"
    with pytest.raises(UpdateError, match="checksum mismatch"):
        download_release(info, dest, opener=_fake_urlopen(b"tampered"))
    assert not dest.exists()


def test_download_release_cleans_up_on_transport_error(tmp_path: Path):
    info = ReleaseInfo(
        version=__version__,
        tag_name=f"v{__version__}",
        asset_name=WINDOWS_ZIP,
        download_url="https://example.com/a.zip",
        size_bytes=None,
        sha256=None,
        published_at=None,
    )

    def broken_opener(request, timeout=None):
        raise OSError("timed out")

    dest = tmp_path / "dl.zip"
    dest.write_bytes(b"partial")
    with pytest.raises(UpdateError, match="Download failed"):
        download_release(info, dest, opener=broken_opener)
    assert not dest.exists()


def test_download_release_stops_after_the_time_limit(tmp_path: Path, monkeypatch):
    import http.client
    import time

    monkeypatch.setattr("scansort.updater.downloader.DOWNLOAD_TIME_LIMIT", 0.02)
    info = replace(_stage_info(tmp_path), size_bytes=None, sha256=None)
    body_size = 200

    class _SlowConnection(io.RawIOBase):
        """Deliver the headers at once and then one byte per read."""

        headers = b"HTTP/1.1 200 OK\r\nContent-Length: 200\r\n\r\n"
        delivered = 0

        def makefile(self, mode):
            return io.BufferedReader(self)

        def readable(self):
            return True

        def readinto(self, buffer):
            data, self.headers = self.headers, b""
            if not data and self.delivered < body_size:
                time.sleep(0.001)
                data = b"x"
                self.delivered += 1
            buffer[: len(data)] = data
            return len(data)

    connection = _SlowConnection()

    def opener(request, timeout=None):
        response = http.client.HTTPResponse(connection)
        response.begin()
        return response

    dest = tmp_path / "dl.zip"
    with pytest.raises(UpdateError, match="not finished"):
        download_release(info, dest, opener=opener)
    # The error alone could also come after the whole body has arrived.
    assert connection.delivered < body_size
    assert not dest.exists()


def test_download_release_keeps_a_file_whose_last_block_is_late(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr("scansort.updater.downloader.DOWNLOAD_TIME_LIMIT", -1)
    data = _release_zip_bytes()
    dest = tmp_path / "dl.zip"
    download_release(_stage_info(tmp_path), dest, opener=_fake_urlopen(data))
    assert dest.read_bytes() == data


def test_extract_bundle_materializes_release_files(tmp_path: Path):
    zip_path = tmp_path / "release.zip"
    zip_path.write_bytes(_release_zip_bytes())
    dest = tmp_path / "staged"
    extract_bundle(zip_path, dest)
    assert (dest / "ScanSort.exe").read_bytes() == b"new-exe"
    assert (dest / "_internal" / "module.py").read_bytes() == b"print('x')\n"
    assert (dest / "emptydir").is_dir()


@pytest.mark.parametrize(
    "entry",
    [
        "../evil.txt",
        "/abs.txt",
        "a/../../evil",
        "C:/evil.txt",
        ".. /evil.txt",
        "a/.. /.. /evil",
        "a/... /evil",
        ".. ./evil",
    ],
)
def test_extract_bundle_rejects_unsafe_members(tmp_path: Path, entry: str):
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(entry, b"boom")
    zip_path = tmp_path / "evil.zip"
    zip_path.write_bytes(buffer.getvalue())
    with pytest.raises(UpdateError, match="Unsafe archive entry"):
        extract_bundle(zip_path, tmp_path / "staged")


def test_extract_bundle_rejects_corrupt_archive_and_missing_exe(tmp_path: Path):
    import zipfile

    zip_path = tmp_path / "corrupt.zip"
    zip_path.write_bytes(b"not a zip")
    with pytest.raises(UpdateError, match="corrupt"):
        extract_bundle(zip_path, tmp_path / "staged1")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("readme.txt", b"hello")
    zip_path.write_bytes(buffer.getvalue())
    with pytest.raises(UpdateError, match="ScanSort.exe"):
        extract_bundle(zip_path, tmp_path / "staged2")


@pytest.mark.parametrize("damage", ["compressed data", "member name"])
def test_extract_bundle_reports_damage_inside_the_archive(tmp_path: Path, damage: str):
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("ScanSort.exe", b"new-exe" * 500)
        archive.writestr("\u00e4.txt", b"text")
    data = bytearray(buffer.getvalue())
    if damage == "compressed data":
        # The data follows the 30 byte header and the name of the first member.
        data[30 + len("ScanSort.exe")] = 0xFF
    else:
        data = data.replace("\u00e4".encode(), b"\xff\xfe")
    zip_path = tmp_path / "damaged.zip"
    zip_path.write_bytes(data)

    with pytest.raises(UpdateError, match="corrupt"):
        extract_bundle(zip_path, tmp_path / "staged")


@pytest.mark.parametrize("method", ["ZIP_LZMA", "ZIP_ZSTANDARD"])
def test_extract_bundle_reports_a_damaged_method_field(tmp_path: Path, method: str):
    """A wrong number hands the data to a decompressor with its own error type."""
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ScanSort.exe", bytes(100))
    data = bytearray(buffer.getvalue())
    data[data.index(b"PK\x01\x02") + 10] = getattr(zipfile, method)
    zip_path = tmp_path / "damaged.zip"
    zip_path.write_bytes(data)

    with pytest.raises(UpdateError, match="corrupt"):
        extract_bundle(zip_path, tmp_path / "staged")


def test_download_and_stage_reuses_cached_archive(tmp_path: Path):
    info = _stage_info(tmp_path)
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    tmp_dir = tmp_path / "apptmp"
    calls: list = []

    def opener(request, timeout=None):
        calls.append(request)
        data = _release_zip_bytes()
        return _BytesResponse(data)

    first = download_and_stage(info, install_dir, tmp_dir, opener=opener)
    assert first.is_dir()
    assert (first / "ScanSort.exe").read_bytes() == b"new-exe"
    assert (tmp_dir / WINDOWS_ZIP).is_file()
    assert len(calls) == 1

    second = download_and_stage(info, install_dir, tmp_dir, opener=opener)
    assert second == first
    assert len(calls) == 1


def test_download_and_stage_redownloads_when_cache_is_stale(tmp_path: Path):
    info = _stage_info(tmp_path, marker=b"second")
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    tmp_dir = tmp_path / "apptmp"
    tmp_dir.mkdir()
    (tmp_dir / WINDOWS_ZIP).write_bytes(b"corrupted cache")

    seen = []
    data = _release_zip_bytes(b"second")

    def opener(request, timeout=None):
        seen.append(1)
        return _BytesResponse(data)

    stage = download_and_stage(info, install_dir, tmp_dir, opener=opener)
    assert seen == [1]
    assert (stage / "ScanSort.exe").read_bytes() == b"second"


def test_download_and_stage_prunes_old_archives_and_resets_stage(tmp_path: Path):
    info = _stage_info(tmp_path, marker=b"third")
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    tmp_dir = tmp_path / "apptmp"
    tmp_dir.mkdir(parents=True)
    (tmp_dir / f"{WINDOWS_ASSET_PREFIX}v0.1.0{WINDOWS_ASSET_SUFFIX}").write_bytes(
        b"old archive"
    )
    leftover = _make_tree(tmp_path, f"ScanSort.stage-{__version__}", "partial")
    (leftover / "junk").write_bytes(b"partial")

    def opener(request, timeout=None):
        return _BytesResponse(_release_zip_bytes(b"third"))

    stage = download_and_stage(info, install_dir, tmp_dir, opener=opener)
    assert (stage / "ScanSort.exe").read_bytes() == b"third"
    assert not (
        tmp_dir / f"{WINDOWS_ASSET_PREFIX}v0.1.0{WINDOWS_ASSET_SUFFIX}"
    ).exists()
    assert not (leftover / "junk").exists()


def test_download_and_stage_cleans_partial_stage_on_corrupt_zip(tmp_path: Path):
    info = replace(_stage_info(tmp_path), sha256=None, size_bytes=None)
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    tmp_dir = tmp_path / "apptmp"
    with pytest.raises(UpdateError, match="corrupt"):
        download_and_stage(
            info, install_dir, tmp_dir, opener=_fake_urlopen(b"not a zip")
        )
    assert not (tmp_path / f"ScanSort.stage-{__version__}").exists()


def test_download_and_stage_tolerates_old_archive_removal_failure(
    tmp_path: Path, monkeypatch
):
    info = _stage_info(tmp_path)
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    tmp_dir = tmp_path / "apptmp"
    tmp_dir.mkdir(parents=True)
    old_zip = tmp_dir / f"{WINDOWS_ASSET_PREFIX}v0.1.0{WINDOWS_ASSET_SUFFIX}"
    old_zip.write_bytes(b"old archive")
    original_unlink = Path.unlink

    def denied_unlink(self, *args, **kwargs):
        if self == old_zip:
            raise OSError("file locked")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", denied_unlink)
    stage = download_and_stage(
        info, install_dir, tmp_dir, opener=_fake_urlopen(_release_zip_bytes())
    )
    assert (stage / "ScanSort.exe").is_file()
    assert old_zip.exists()


def test_download_release_handles_http_exception(tmp_path: Path):
    import http.client

    info = ReleaseInfo(
        version=__version__,
        tag_name=f"v{__version__}",
        asset_name=WINDOWS_ZIP,
        download_url="https://example.com/a.zip",
        size_bytes=None,
        sha256=None,
        published_at=None,
    )

    class _BrokenResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read1(self, n=-1):
            raise http.client.IncompleteRead(b"x", 100)

    def broken_opener(request, timeout=None):
        return _BrokenResponse()

    dest = tmp_path / "dl.zip"
    with pytest.raises(UpdateError, match="Download failed"):
        download_release(info, dest, opener=broken_opener)
    assert not dest.exists()


def test_download_and_stage_cleans_stage_on_extract_runtime_error(
    tmp_path: Path, monkeypatch
):
    from scansort.updater import downloader

    info = MagicMock()
    info.asset_name = WINDOWS_ZIP
    info.version = __version__
    info.sha256 = None
    info.size_bytes = None
    install_dir = tmp_path / "ScanSort"
    install_dir.mkdir()

    monkeypatch.setattr(
        downloader, "download_release", MagicMock(return_value=tmp_path / "a.zip")
    )
    monkeypatch.setattr(
        downloader, "extract_bundle", MagicMock(side_effect=RuntimeError("encrypted"))
    )

    with pytest.raises(RuntimeError):
        download_and_stage(info, install_dir, tmp_path / "tmp")
    leftover = list(install_dir.parent.glob("ScanSort.stage-*"))
    assert leftover == []


def test_extract_bundle_enforces_uncompressed_size_cap(tmp_path: Path, monkeypatch):
    """F54: a zip whose actual expanded bytes exceed the cap must be rejected."""
    import zipfile

    from scansort.updater import downloader

    monkeypatch.setattr(downloader, "MAX_UNCOMPRESSED_BYTES", 100)
    zip_path = tmp_path / "bomb.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("ScanSort.exe", b"x" * 500)

    with pytest.raises(UpdateError, match="size cap"):
        extract_bundle(zip_path, tmp_path / "staged")


def test_download_and_stage_refuses_unclearable_stage_dir(tmp_path: Path, monkeypatch):
    """F55: an uncleared staging dir must abort, not overlay a hybrid tree."""
    import scansort.updater.downloader as downloader

    info = _stage_info(tmp_path)
    install_dir = _make_tree(tmp_path, "ScanSort", "old")
    tmp_dir = tmp_path / "apptmp"
    stage_dir = tmp_path / f"ScanSort.stage-{__version__}"
    stage_dir.mkdir()
    (stage_dir / "junk").write_bytes(b"stale")

    # Simulate an AV/locked file that prevents rmtree from clearing the dir.
    monkeypatch.setattr(downloader.shutil, "rmtree", lambda *args, **kwargs: None)

    with pytest.raises(UpdateError, match="staging directory"):
        download_and_stage(
            info,
            install_dir,
            tmp_dir,
            opener=_fake_urlopen(_release_zip_bytes()),
        )
