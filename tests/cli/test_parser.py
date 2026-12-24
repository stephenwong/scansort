"""Unit tests for scansort.cli.parser module."""

from pathlib import Path

import pytest

from scansort import __version__
from scansort.cli.parser import build_parser
from scansort.core import constants


def test_build_parser():
    parser = build_parser()
    args = parser.parse_args(["watch", "--dry-run"])
    assert args.command == "watch"
    assert args.dry_run is True

    args_cfg = parser.parse_args(["config", "--set-key", "AIzaSyTest123"])
    assert args_cfg.command == "config"
    assert args_cfg.set_key == "AIzaSyTest123"


def test_build_parser_self_update_argument_suppressed():
    parser = build_parser()
    help_text = parser.format_help()
    assert "--self-update" not in help_text

    args = parser.parse_args(
        ["--self-update", "1234", "staged_dir", "install_dir", __version__]
    )
    assert args.self_update == ["1234", "staged_dir", "install_dir", __version__]


def test_build_parser_new_subcommands():
    parser = build_parser()

    # logs
    args_logs = parser.parse_args(["logs", "-n", "10", "--level", "ERROR", "--follow"])
    assert args_logs.command == "logs"
    assert args_logs.lines == 10
    assert args_logs.level == "ERROR"
    assert args_logs.follow is True

    # history
    args_hist = parser.parse_args(
        [
            "history",
            "-n",
            "5",
            "--status",
            "SUCCESS",
            "-q",
            "tax",
            "--json",
            "--reverse",
        ]
    )
    assert args_hist.command == "history"
    assert args_hist.limit == 5
    assert args_hist.status == "SUCCESS"
    assert args_hist.search == "tax"
    assert args_hist.json is True
    assert args_hist.reverse is True

    # stats
    args_stats = parser.parse_args(["stats", "--json"])
    assert args_stats.command == "stats"
    assert args_stats.json is True

    # help
    args_help = parser.parse_args(["help", "watch"])
    assert args_help.command == "help"
    assert args_help.command_name == "watch"

    # completion
    args_comp = parser.parse_args(["completion", "bash"])
    assert args_comp.command == "completion"
    assert args_comp.shell == "bash"


def test_parser_history_status_accepts_reviewed():
    """F21: the review pipeline writes REVIEWED; it must be a valid --status."""
    args = build_parser().parse_args(["history", "--status", "REVIEWED"])
    assert args.status == "REVIEWED"


def test_build_parser_memory_subcommand():
    parser = build_parser()
    args = parser.parse_args(["memory", "--list", "-n", "5"])
    assert args.command == "memory"
    assert args.memory_list is True
    assert args.limit == 5
    args = parser.parse_args(["memory", "--forget-folder", "Bills/Power"])
    assert args.memory_forget_folder == "Bills/Power"
    args = parser.parse_args(["memory", "--clear"])
    assert args.memory_clear is True
    args = parser.parse_args(["memory", "--rebuild", "--json"])
    assert args.memory_rebuild is True
    assert args.json is True


def test_parser_rejects_combined_memory_action_flags():
    """The memory actions are mutually exclusive; combining them exits 2."""
    import pytest

    for combo in (
        ["memory", "--list", "--clear"],
        ["memory", "--rebuild", "--forget-folder", "Bills"],
        ["memory", "--clear", "--rebuild"],
    ):
        with pytest.raises(SystemExit) as exc:
            build_parser().parse_args(combo)
        assert exc.value.code == 2


def test_parser_rejects_out_of_range_max_depth():
    """F22: --max-depth must be range-checked at the parser level."""
    import pytest

    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["config", "--max-depth", "99"])
    assert exc.value.code == 2


def test_parser_rejects_out_of_range_update_interval():
    """F22: --update-check-interval must be range-checked at the parser level."""
    import pytest

    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["config", "--update-check-interval", "61"])
    assert exc.value.code == 2


def test_parser_accepts_in_range_bounded_values():
    args = build_parser().parse_args(
        ["config", "--max-depth", "5", "--update-check-interval", "7"]
    )
    assert args.max_depth == 5
    assert args.update_check_interval == 7


@pytest.mark.parametrize(
    "status",
    sorted(
        value for name, value in vars(constants).items() if name.startswith("STATUS_")
    ),
)
def test_parser_history_accepts_every_status_the_app_writes(status):
    args = build_parser().parse_args(["history", "--status", status])
    assert args.status == status


@pytest.mark.parametrize("path", ["", "  "])
@pytest.mark.parametrize(
    "command",
    [
        ["watch", "--watch-folder"],
        ["watch", "--documents-root"],
        ["config", "--watch-folder"],
        ["config", "--documents-folder"],
        ["ocr-backfill"],
    ],
)
def test_parser_rejects_blank_paths(capsys, command, path):
    """A blank path would mean the current folder."""
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args([*command, path])
    assert exc.value.code == 2
    assert "path must not be empty" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("command", "attribute"), [("file", "files"), ("ocr-backfill", "targets")]
)
def test_parser_accepts_a_name_with_a_leading_dash(command: str, attribute: str):
    """The Linux file manager scripts put two dashes before the name."""
    args = build_parser().parse_args([command, "--", "-scan.pdf"])
    assert getattr(args, attribute) == [Path("-scan.pdf")]
