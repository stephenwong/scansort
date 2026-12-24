"""Tests for the packages that import their exported names on first use."""

import importlib
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "package",
    [
        "scansort.classification",
        "scansort.cli",
        "scansort.core",
        "scansort.logging",
        "scansort.pipeline",
        "scansort.platform",
    ],
)
def test_lazy_exports_resolve_and_other_names_do_not(package: str):
    module = importlib.import_module(package)
    with pytest.raises(AttributeError, match=f"{package}.* 'no_such_name'"):
        _ = module.no_such_name
    assert module.__all__
    assert [name for name in module.__all__ if not hasattr(module, name)] == []


def test_instance_guard_export_is_the_function_after_its_module_was_loaded():
    """A new interpreter, because the result depends on the order of the imports."""
    code = (
        "from scansort.platform.instance_guard import instance_guard as function\n"
        "from scansort.platform import instance_guard\n"
        "print(instance_guard is function)\n"
    )
    result = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert result.stdout.strip() == "True"
