"""``scripts/check_dist.py``: the CI checks of the built wheel and of the production install."""

from __future__ import annotations

import importlib.util
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_dist", REPO / "scripts" / "check_dist.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("check_dist", module)
    spec.loader.exec_module(module)
    return module


check_dist = _load()


def make_wheel(path: Path, members: set[str]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name in sorted(members):
            archive.writestr(name, b"")
    return path


def test_package_files_cover_the_runtime_data() -> None:
    files = check_dist.package_files()
    for rel in check_dist.RUNTIME_DATA:
        assert f"automation_server/{rel}" in files
    assert any(name.startswith("automation_server/static/vendor/htmx-") for name in files)
    assert not any("__pycache__" in name or name.endswith(".pyc") for name in files)


def test_a_complete_wheel_passes(tmp_path: Path) -> None:
    wheel = make_wheel(tmp_path / "ok.whl", check_dist.package_files())
    assert check_dist.check_wheels([wheel]) == []
    assert check_dist.main(["wheel", str(wheel)]) == 0


@pytest.mark.parametrize(
    "dropped",
    ["automation_server/static/js/panel.js", "automation_server/auth/data/common_passwords.txt"],
)
def test_a_wheel_missing_package_data_fails(
    tmp_path: Path, dropped: str, capsys: pytest.CaptureFixture[str]
) -> None:
    wheel = make_wheel(tmp_path / "bad.whl", check_dist.package_files() - {dropped})
    assert check_dist.check_wheels([wheel]) == [f"bad.whl: missing {dropped}"]
    assert check_dist.main(["wheel", str(wheel)]) == 1
    assert dropped in capsys.readouterr().err


def test_a_wheel_without_the_vendored_htmx_fails(tmp_path: Path) -> None:
    members = {n for n in check_dist.package_files() if "/static/vendor/" not in n}
    problems = check_dist.check_wheel(make_wheel(tmp_path / "x.whl", members), members)
    assert problems == ["x.whl: no vendored htmx under automation_server/static/vendor/"]


def test_every_module_imports() -> None:
    assert check_dist.import_all() == []


def test_the_dev_environment_is_not_a_production_install() -> None:
    """Run from the dev environment (editable src/, pytest present), ``installed`` must refuse."""
    problems = check_dist.check_installed()
    assert any("not from an installed wheel" in p for p in problems)
    assert any(p.startswith("pytest is installed") for p in problems)
