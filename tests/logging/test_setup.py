"""Unit tests for persistent rotating file logging (scansort.logging.setup)."""

import logging
import logging.handlers
import os
from pathlib import Path

import pytest

from scansort.core.constants import LOG_FILENAME
from scansort.logging import configure_file_logging


def _root_file_handlers(log_dir: Path) -> list[logging.Handler]:
    """Return root-logger file handlers bound to ``log_dir``'s log file."""
    target = (log_dir / LOG_FILENAME).resolve()
    return [
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, logging.handlers.RotatingFileHandler)
        and Path(handler.baseFilename).resolve() == target
    ]


def test_configure_creates_rotating_handler_and_records_messages(tmp_path: Path):
    handler = configure_file_logging(tmp_path)
    assert handler is not None
    assert isinstance(handler, logging.handlers.RotatingFileHandler)
    assert handler.level == logging.INFO
    assert (tmp_path / LOG_FILENAME).is_file()

    test_logger = logging.getLogger("scansort.testlogging")
    test_logger.warning("classification failed for %s", "scan001.pdf")
    test_logger.info("startup complete")

    lines = (tmp_path / LOG_FILENAME).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert lines[0].endswith(
        "WARNING scansort.testlogging: classification failed for scan001.pdf"
    )
    assert lines[1].endswith("INFO scansort.testlogging: startup complete")


def test_configure_filters_debug_messages(tmp_path: Path):
    configure_file_logging(tmp_path)
    logging.getLogger("scansort.testlogging").debug("sensitive debug detail")
    lines = (tmp_path / LOG_FILENAME).read_text(encoding="utf-8").splitlines()
    assert lines == []


def test_configure_keeps_routine_watchfiles_messages_out_of_the_log(tmp_path: Path):
    """In polling mode watchfiles reports a missing folder several times a second."""
    configure_file_logging(tmp_path)
    logging.getLogger("watchfiles.main").info("rust poll")
    logging.getLogger("watchfiles.main").warning("watch failed")
    lines = (tmp_path / LOG_FILENAME).read_text(encoding="utf-8").splitlines()
    assert [line.rpartition(": ")[2] for line in lines] == ["watch failed"]


def test_configure_reuses_existing_handler_without_duplicates(tmp_path: Path):
    first = configure_file_logging(tmp_path)
    assert first is not None
    test_logger = logging.getLogger("scansort.testlogging")
    test_logger.warning("first message")

    second = configure_file_logging(tmp_path)

    assert second is first
    assert _root_file_handlers(tmp_path) == [first]
    console_handlers = [
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, logging.StreamHandler)
        and getattr(handler, "_scansort_console_handler", False)
    ]
    assert len(console_handlers) == 1
    assert console_handlers[0].level == logging.WARNING

    test_logger.warning("second message")
    lines = (tmp_path / LOG_FILENAME).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert lines[0].endswith("first message")
    assert lines[1].endswith("second message")


def test_configure_attaches_console_handler_preserving_stderr_warnings(
    tmp_path: Path, capsys
):
    configure_file_logging(tmp_path)
    logging.getLogger("scansort.testlogging").warning("visible on stderr")
    assert "visible on stderr" in capsys.readouterr().err


def test_configure_returns_none_when_log_dir_creation_fails(tmp_path: Path):
    blocker = tmp_path / "a_regular_file"
    blocker.write_text("not a directory")
    assert configure_file_logging(blocker / "subdir") is None
    assert not _root_file_handlers(blocker / "subdir")


def test_configure_returns_none_when_log_file_cannot_be_opened(tmp_path: Path, capsys):
    (tmp_path / LOG_FILENAME).mkdir()
    assert configure_file_logging(tmp_path, level=logging.DEBUG) is None
    assert not _root_file_handlers(tmp_path)
    logging.getLogger("scansort.testlogging").debug("verbose detail")
    assert "verbose detail" in capsys.readouterr().err


def test_configure_uses_default_app_dir_when_not_given(monkeypatch, tmp_path: Path):
    app_dir = tmp_path / "appdata"
    monkeypatch.setattr("scansort.logging.setup.get_default_app_dir", lambda: app_dir)
    handler = configure_file_logging()
    assert handler is not None
    assert (app_dir / LOG_FILENAME).is_file()


def test_configure_file_logging_debug_level(tmp_path: Path):
    handler = configure_file_logging(tmp_path, level=logging.DEBUG)
    assert handler is not None
    assert handler.level == logging.DEBUG
    assert logging.getLogger().level == logging.DEBUG
    log_file = tmp_path / LOG_FILENAME
    assert log_file.exists()


def test_main_cli_wires_file_logging_into_app_dir(monkeypatch, tmp_path: Path, capsys):
    import scansort.__main__ as cli_module
    from scansort.logging.setup import configure_file_logging as real_configure

    monkeypatch.setattr(cli_module, "configure_file_logging", real_configure)
    monkeypatch.setattr("scansort.cli.root.configure_file_logging", real_configure)
    monkeypatch.setattr("scansort.logging.setup.get_default_app_dir", lambda: tmp_path)
    monkeypatch.setattr("scansort.cli.undo.get_default_app_dir", lambda: tmp_path)
    monkeypatch.setattr("scansort.core.config.get_default_app_dir", lambda: tmp_path)

    exit_code = cli_module.main_cli(["undo"])

    assert exit_code == 0
    assert (tmp_path / LOG_FILENAME).is_file()
    assert "No reversible" in capsys.readouterr().out


def test_file_log_keeps_records_about_undecodable_names(tmp_path: Path):
    configure_file_logging(tmp_path)
    logging.getLogger("scansort.testlogging").warning("Failed: %s", "re\udce7u.pdf")
    log = (tmp_path / LOG_FILENAME).read_text(encoding="utf-8")
    assert "Failed: re\\udce7u.pdf" in log


def _small_rotating_log(tmp_path: Path, monkeypatch) -> Path:
    """Attach a log that rotates after a few records and already has backups."""
    log_file = tmp_path / LOG_FILENAME
    for number in (1, 2, 3):
        log_file.with_name(f"{LOG_FILENAME}.{number}").write_text(f"backup {number}")
    monkeypatch.setattr("scansort.logging.setup._LOG_MAX_BYTES", 300)
    configure_file_logging(tmp_path)
    return log_file


def test_file_log_loses_nothing_while_another_process_holds_it(
    tmp_path: Path, monkeypatch
):
    """Windows refuses to rename a log that a second process has open."""
    log_file = _small_rotating_log(tmp_path, monkeypatch)

    def refuse_live_log(real_function):
        def rename(source, target):
            if Path(source) == log_file:
                raise PermissionError(13, "used by another process")
            real_function(source, target)

        return rename

    with monkeypatch.context() as held:
        held.setattr(os, "rename", refuse_live_log(os.rename))
        held.setattr(os, "replace", refuse_live_log(os.replace))
        for number in range(20):
            logging.getLogger("scansort.testlogging").info("record %d", number)

    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert [line.rsplit(maxsplit=1)[1] for line in lines] == [
        str(number) for number in range(20)
    ]
    for number in (1, 2, 3):
        backup = log_file.with_name(f"{LOG_FILENAME}.{number}")
        assert backup.read_text() == f"backup {number}"

    logging.getLogger("scansort.testlogging").info("record after the release")
    assert log_file.read_text(encoding="utf-8").count("record") == 1
    first_backup = log_file.with_name(f"{LOG_FILENAME}.1")
    assert first_backup.read_text(encoding="utf-8").splitlines() == lines
    assert log_file.with_name(f"{LOG_FILENAME}.3").read_text() == "backup 2"
    assert not log_file.with_name(f"{LOG_FILENAME}.0").exists()


@pytest.mark.parametrize("second_process", [False, True])
def test_file_log_loses_nothing_when_a_backup_is_open_elsewhere(
    tmp_path: Path, monkeypatch, second_process: bool
):
    """Windows refuses to move or delete a backup that another program reads."""
    log_file = _small_rotating_log(tmp_path, monkeypatch)
    first_backup = log_file.with_name(f"{LOG_FILENAME}.1")
    refusals = []

    def like_windows(real_function):
        def call(source, *target):
            if first_backup in map(Path, (source, *target)) and not refusals:
                refusals.append(source)
                if second_process:
                    # It opens a new log while the old one is set aside.
                    log_file.write_text("x record other\n", encoding="utf-8")
                raise PermissionError(13, "used by another process")
            if target and Path(target[0]).exists():
                raise FileExistsError(17, "exists")
            real_function(source, *target)

        return call

    monkeypatch.setattr(os, "rename", like_windows(os.rename))
    monkeypatch.setattr(os, "remove", like_windows(os.remove))
    # Enough records for the refused rollover and the one after it.
    for number in range(9):
        logging.getLogger("scansort.testlogging").info("record %d", number)

    assert refusals
    written = "".join(
        path.read_text(encoding="utf-8") for path in tmp_path.glob(f"{LOG_FILENAME}*")
    )
    for number in range(9):
        assert written.count(f"record {number}\n") == 1
    assert written.count("record other\n") == second_process
    assert not log_file.with_name(f"{LOG_FILENAME}.0").exists()
