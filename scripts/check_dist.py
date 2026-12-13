#!/usr/bin/env python3
"""Check the built wheel and the production install (CI runs both; architecture §13, §14.1).

    uv run python scripts/check_dist.py wheel dist/automation_server-*.whl
    .venv-prod/bin/python scripts/check_dist.py installed

The service runs from the **installed wheel** in an environment without the dev dependency group
(``deploy/install.sh``: ``uv sync --locked --no-dev --no-editable``), while the tests and the smoke test
run against ``src/`` in the dev environment. So CI checks the gap separately:

``wheel``
    every file of the package under ``src/automation_server/`` (static CSS/JS/icons, the vendored htmx,
    the password blocklist, ...) is in each wheel given, at the same path;
``installed``
    run with the interpreter of a ``--no-dev --no-editable`` environment: the package is an installed
    copy (not ``src/``), no dev-only package such as pytest is present, every module imports, and the
    package data the server opens at runtime is there.

Exit status 0 when everything checks out, 1 otherwise (each problem is printed).
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import pkgutil
import sys
import zipfile
from collections.abc import Iterable, Sequence
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PACKAGE = "automation_server"
SRC = REPO / "src" / PACKAGE
RUNTIME_DATA = (
    "static/js/panel.js",
    "static/css/tokens.css",
    "static/icons/sprite.svg",
    "auth/data/common_passwords.txt",
)
"""Package data the server opens at runtime (a sample: ``wheel`` compares every file)."""
VENDORED = "static/vendor/htmx-*.min.js"
DEV_ONLY = ("pytest", "ruff")
"""Packages that exist only in the dev dependency group."""


def package_files(root: Path = SRC, package: str = PACKAGE) -> set[str]:
    """Every file of the package as a wheel member name (``automation_server/static/js/panel.js``)."""
    return {
        f"{package}/{path.relative_to(root).as_posix()}"
        for path in root.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    }


def check_wheel(wheel: Path, expected: set[str]) -> list[str]:
    with zipfile.ZipFile(wheel) as archive:
        members = set(archive.namelist())
    problems = [f"{wheel.name}: missing {name}" for name in sorted(expected - members)]
    if not any(name.startswith(f"{PACKAGE}/static/vendor/htmx-") for name in members):
        problems.append(f"{wheel.name}: no vendored htmx under {PACKAGE}/static/vendor/")
    return problems


def check_wheels(wheels: Iterable[Path], root: Path = SRC) -> list[str]:
    expected = package_files(root)
    missing_src = [rel for rel in RUNTIME_DATA if f"{PACKAGE}/{rel}" not in expected]
    if missing_src:
        return [f"{root}: missing {rel} (is this the repository's src/ tree?)" for rel in missing_src]
    problems: list[str] = []
    wheels = list(wheels)
    if not wheels:
        problems.append("no wheel given")
    for wheel in wheels:
        problems += check_wheel(wheel, expected)
    return problems


def import_all(package: str = PACKAGE) -> list[str]:
    """Import every module of ``package``; one line per module that fails."""
    root = importlib.import_module(package)
    problems = []
    for module in pkgutil.walk_packages(root.__path__, f"{package}."):
        if module.name.endswith("__main__"):
            continue
        try:
            importlib.import_module(module.name)
        except Exception as exc:  # report every failure, not only the first
            problems.append(f"import {module.name}: {type(exc).__name__}: {exc}")
    return problems


def check_installed() -> list[str]:
    location = Path(importlib.import_module(PACKAGE).__file__ or "").resolve().parent
    problems = []
    src = SRC.resolve()
    if location == src or src in location.parents:
        problems.append(f"{PACKAGE} is imported from {location} (src/), not from an installed wheel")
    problems += [
        f"{name} is installed: this is not a --no-dev environment"
        for name in DEV_ONLY
        if importlib.util.find_spec(name) is not None
    ]
    problems += import_all()
    problems += [f"missing package data: {rel}" for rel in RUNTIME_DATA if not (location / rel).is_file()]
    if not list(location.glob(VENDORED)):
        problems.append(f"missing package data: {VENDORED}")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="check", required=True)
    wheel = sub.add_parser("wheel", help="every package file is in the wheel(s)")
    wheel.add_argument("wheels", nargs="+", type=Path)
    sub.add_parser("installed", help="the running interpreter has a production install")
    args = parser.parse_args(argv)
    problems = check_wheels(args.wheels) if args.check == "wheel" else check_installed()
    for problem in problems:
        print(f"check_dist: {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"check_dist: {args.check}: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
