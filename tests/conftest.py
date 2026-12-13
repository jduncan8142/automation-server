"""Shared fixtures.

- ``data_dir``: a fresh copy of ``examples/demo`` in ``tmp_path`` (config.toml + seed.toml + brand/).
- ``make_settings`` / ``settings``: :class:`Settings` bound to that data dir, with ``testserver``
  allowed as a Host (TestClient's default) and the environment scrubbed of ``AUTOMATION_*``.
- ``fake_clock``: a :class:`FakeClock`.
- ``app`` / ``client``: ``TestClient(create_app(settings))`` used **as a context manager**, so the
  lifespan (migrations, seed import, services) runs.
- ``db`` / ``repo``: a migrated SQLite database in ``tmp_path`` and a repository on it.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from automation_server.app import create_app
from automation_server.clock import FakeClock
from automation_server.db.engine import Database
from automation_server.db.repo import Repo
from automation_server.settings import Settings

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = REPO_ROOT / "examples"
FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(autouse=True)
def _restore_umask() -> Iterator[None]:
    """``cli.main`` sets ``umask 077`` for the process; keep tests independent of that."""
    previous = os.umask(0o022)
    os.umask(previous)
    yield
    os.umask(previous)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never see the developer's AUTOMATION_* / STATE_DIRECTORY environment."""
    for key in list(os.environ):
        if key.startswith("AUTOMATION_") or key == "STATE_DIRECTORY":
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    target = tmp_path / "instance"
    shutil.copytree(EXAMPLES / "demo", target)
    return target


@pytest.fixture
def make_settings(data_dir: Path) -> Callable[..., Settings]:
    def factory(**overrides: Any) -> Settings:
        server = {"allowed_hosts": ["testserver", "localhost", "127.0.0.1"], **overrides.pop("server", {})}
        return Settings(data_dir=overrides.pop("data_dir", data_dir), server=server, **overrides)

    return factory


@pytest.fixture
def settings(make_settings: Callable[..., Settings]) -> Settings:
    return make_settings()


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "test.db")
    database.migrate(backup_dir=tmp_path / "backups")
    yield database
    database.close()


@pytest.fixture
def repo(db: Database, fake_clock: FakeClock) -> Repo:
    return Repo(db, clock=fake_clock)
