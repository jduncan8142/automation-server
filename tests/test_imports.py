"""Every module imports cleanly, and the white-label/dependency rules hold for Foundation code."""

from __future__ import annotations

import importlib
import pkgutil
import re
from pathlib import Path

import pytest

import automation_server

SRC = Path(automation_server.__file__).resolve().parent
MODULES = sorted(
    m.name
    for m in pkgutil.walk_packages(automation_server.__path__, "automation_server.")
    if not m.name.endswith("__main__")
)


@pytest.mark.parametrize("name", MODULES)
def test_module_imports(name: str) -> None:
    importlib.import_module(name)


def test_core_and_drivers_do_not_import_web_layers() -> None:
    pattern = re.compile(r"^\s*(from|import)\s+automation_server\.(api|web|live)\b", re.MULTILINE)
    for path in [*SRC.joinpath("core").rglob("*.py"), *SRC.joinpath("drivers").rglob("*.py")]:
        assert not pattern.search(path.read_text(encoding="utf-8")), path


def test_only_the_registry_names_the_sim_driver_class() -> None:
    """Simulate goes through the driver-neutral ``drivers.base.Simulation`` hook (``simulation_of``):
    core and the web layers never import the ``sim`` driver class to recognise a simulated device."""
    pattern = re.compile(r"automation_server\.drivers\.sim\b|\bSimDriver\b")
    for path in [*SRC.joinpath("core").rglob("*.py"), *SRC.joinpath("web").rglob("*.py")]:
        assert not pattern.search(path.read_text(encoding="utf-8")), path


def test_no_fasthtml_star_import_outside_web() -> None:
    for path in SRC.rglob("*.py"):
        if "web" in path.relative_to(SRC).parts:
            continue
        assert "from fasthtml.common import *" not in path.read_text(encoding="utf-8"), path


def test_no_org_names_in_src() -> None:
    # Organisation names: tests/test_white_label.py (its denylist, plus a private site's own list).
    patterns = [re.compile(r"\bprotosrv", re.IGNORECASE)]
    for path in SRC.rglob("*"):
        if path.suffix in {".py", ".css", ".js", ".svg", ".html", ".toml"}:
            text = path.read_text(encoding="utf-8")
            assert not any(p.search(text) for p in patterns), path
