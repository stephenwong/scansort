"""Shared helpers for formatting ScanSort executable invocations."""

import shlex
import sys


def build_executable_invocation(
    executable_path: str | None, args: str, *, shell_script: bool = False
) -> str:
    """Format a quoted ScanSort invocation with trailing *args*.

    Uses an explicit executable path when provided, the frozen executable when
    bundled, and ``sys.executable -P -m scansort`` in development (``-P`` keeps
    the folder the command starts in off the module search path). A *shell_script*
    needs quotes of its own, because ``$`` is special between double quotes.
    """
    program = executable_path or sys.executable
    base_cmd = shlex.quote(program) if shell_script else f'"{program}"'
    if not executable_path and not getattr(sys, "frozen", False):
        base_cmd += " -P -m scansort"
    return f"{base_cmd} {args}"
