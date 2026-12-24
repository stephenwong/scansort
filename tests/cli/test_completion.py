"""Unit tests for scansort.cli.completion module."""

import argparse
import re
import shutil
import subprocess
import sys

import pytest

from scansort.cli.completion import _SHELL_TEMPLATES, _SUBCOMMANDS
from scansort.cli.parser import build_parser
from scansort.cli.root import main_cli
from scansort.core.constants import FILING_STATUSES


def test_completion_templates_cover_all_subcommands():
    """Every shell template must advertise the canonical subcommand inventory."""
    for shell, template in _SHELL_TEMPLATES.items():
        assert "__SCAN_SORT" not in template
        for name in _SUBCOMMANDS:
            assert name in template, f"{shell} completion missing {name}"


def test_bash_config_completion_includes_ocr_flags():
    """Bash config opts must not drift behind the other shell templates."""
    bash = _SHELL_TEMPLATES["bash"]
    config_line = next(
        line
        for line in bash.splitlines()
        if line.strip().startswith("opts=") and "--get" in line
    )
    tokens = config_line.replace('opts="', "").replace('"', "").split()
    assert "--ocr" in tokens
    assert "--ocr-menu" in tokens


@pytest.mark.parametrize(
    ("shell", "expected_snippets"),
    [
        ("bash", ["_scansort_completion", "watch", "history", "review"]),
        ("zsh", ["#compdef scansort", "watch", "review"]),
        ("fish", ["complete -c scansort", "review"]),
        ("powershell", ["Register-ArgumentCompleter", "scansort", "review"]),
    ],
)
def test_completion_supported_shells(capsys, shell, expected_snippets):
    exit_code = main_cli(["completion", shell])
    assert exit_code == 0
    captured = capsys.readouterr()
    for snippet in expected_snippets:
        assert snippet in captured.out


def test_fish_review_gui_and_cli_are_distinct_completions():
    """The review gui/cli registrations must be separate complete commands."""
    fish = _SHELL_TEMPLATES["fish"]
    assert 'dialog"complete' not in fish
    gui = [line for line in fish.splitlines() if "-l gui" in line]
    cli = [line for line in fish.splitlines() if "-l cli" in line]
    assert len(gui) == 1
    assert len(cli) == 1
    assert gui[0] != cli[0]
    assert cli[0].startswith("complete -c scansort")


def test_completion_invalid_shell():
    with pytest.raises(SystemExit) as exc_info:
        main_cli(["completion", "invalid_shell"])
    assert exc_info.value.code != 0


def test_completion_direct_call_unsupported_shell(capsys):
    import argparse

    from scansort.cli.completion import handle_completion

    code = handle_completion(argparse.Namespace(shell="elvish"))
    assert code == 1
    assert "Unsupported shell" in capsys.readouterr().err


def _subparsers() -> dict[str, argparse.ArgumentParser]:
    (action,) = (
        action
        for action in build_parser()._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    return action.choices


def _offered_options(shell: str, subcommand: str) -> set[str]:
    """Return the long options that a template offers behind one subcommand."""
    template = _SHELL_TEMPLATES[shell]
    name = re.escape(subcommand)
    if shell == "fish":
        lines = [
            line
            for line in template.splitlines()
            if line.startswith("complete")
            and (" -n " not in line or f'seen_subcommand_from {subcommand}"' in line)
        ]
        return {f"--{long}" for long in re.findall(r" -l (\S+)", "\n".join(lines))}
    # The last pattern of a shell finds what it offers without a branch of its own.
    patterns = {
        "bash": [rf"^ +{name}\)\n(.*?);;", r"^ +\*\)\n(.*?);;"],
        "zsh": [rf"^ +{name}\)\n(.*?);;"],
        "powershell": [
            rf"-contains '{name}'[^\n]*\{{\n(.*?)\n    \}}",
            r"\$flags = @\((.*?)\)",
        ],
    }[shell]
    found = [re.search(p, template, re.DOTALL | re.MULTILINE) for p in patterns]
    texts = [match[1] for match in found if match]
    if shell == "bash":
        texts = texts[:1]
    return set(re.findall(r"--[a-z][a-z-]*", " ".join(texts)))


@pytest.mark.parametrize("subcommand", sorted(_subparsers()))
@pytest.mark.parametrize("shell", sorted(_SHELL_TEMPLATES))
def test_completion_offers_exactly_the_options_of_the_parser(shell, subcommand):
    everywhere = {"--help", "--verbose"}
    accepted = {
        option
        for action in _subparsers()[subcommand]._actions
        for option in action.option_strings
        if option.startswith("--")
    }
    offered = _offered_options(shell, subcommand)
    assert offered - everywhere == accepted - everywhere


@pytest.mark.parametrize(
    ("shell", "pattern"),
    [("zsh", r"--status\[.*?\((.*?)\)'"), ("fish", r'-l status .*?-a "(.*?)"')],
)
def test_completion_offers_every_history_status(shell, pattern):
    offered = re.search(pattern, _SHELL_TEMPLATES[shell])[1].split()
    assert sorted(offered) == sorted(FILING_STATUSES)


def test_fish_options_with_a_value_do_not_offer_file_names():
    lines = _SHELL_TEMPLATES["fish"].splitlines()
    for name, parser in _subparsers().items():
        for action in parser._actions:
            options = [o[2:] for o in action.option_strings if o.startswith("--")]
            if not options or action.nargs == 0:
                continue
            (line,) = (
                line
                for line in lines
                if f'from {name}"' in line and f" -l {options[0]} " in line
            )
            assert re.search(r" -[xr] ", line), line


def test_zsh_leaves_options_after_the_subcommand_to_the_subcommand():
    assert '_arguments -C -A "-*"' in _SHELL_TEMPLATES["zsh"]


def _bash_completions(tmp_path, *words: str) -> list[str]:
    """Return what the real bash offers for the last of *words*."""
    bash = shutil.which("bash")
    if sys.platform == "win32" or bash is None:
        pytest.skip("needs a POSIX bash")
    script = tmp_path / "scansort.bash"
    script.write_text(_SHELL_TEMPLATES["bash"], encoding="utf-8")
    code = (
        'source "$1"; shift; COMP_WORDS=(scansort "$@"); COMP_CWORD=$#; '
        "_scansort_completion; printf '%s\\n' \"${COMPREPLY[@]}\""
    )
    result = subprocess.run(
        [bash, "--norc", "-c", code, "bash", str(script), *words],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.split()


@pytest.mark.parametrize(
    "words",
    [
        ("file", ""),
        ("ocr-backfill", ""),
        ("watch", "--watch-folder", ""),
        ("config", "--documents-folder", ""),
    ],
)
def test_bash_leaves_paths_to_the_file_name_completion(tmp_path, words):
    """Without a match of its own, bash falls back to file and folder names."""
    assert _bash_completions(tmp_path, *words) == []
    last_line = _SHELL_TEMPLATES["bash"].rstrip().splitlines()[-1]
    assert "-o bashdefault -o default" in last_line


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        (("--dry-run", "un"), ["undo"]),
        (("--verbose", "watch", "--w"), ["--watch-folder"]),
        (("rescan", "--do"), ["--doctor"]),
        (("undo", "--dr"), []),
    ],
)
def test_bash_completes_behind_global_flags(tmp_path, words, expected):
    assert _bash_completions(tmp_path, *words) == expected
