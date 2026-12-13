"""Fixtures for the service-level tests (helpers live in ``tests/core/support.py``)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from tests.core.support import Harness, HarnessFactory, RecordingPublisher, demo_site

from automation_server.audit import AuditLog
from automation_server.auth.secrets import SecretStore
from automation_server.clock import FakeClock
from automation_server.core.controls import ControlService
from automation_server.core.model import SiteConfig
from automation_server.core.state import StateStore
from automation_server.db.repo import Repo
from automation_server.drivers.manager import DeviceManager
from automation_server.drivers.registry import DriverRegistry, load_registry


@pytest.fixture
def secrets_store(tmp_path: Path) -> SecretStore:
    store = SecretStore(tmp_path / "secrets")
    store.ensure()
    return store


@pytest.fixture
def registry() -> DriverRegistry:
    return load_registry(include_entry_points=False)


@pytest.fixture
async def make_harness(
    repo: Repo, fake_clock: FakeClock, registry: DriverRegistry, secrets_store: SecretStore
) -> AsyncIterator[HarnessFactory]:
    made: list[Harness] = []

    async def factory(
        site: SiteConfig | None = None,
        *,
        start: bool = True,
        write_site: bool = True,
        **service_options: Any,
    ) -> Harness:
        if write_site:
            repo.replace_site(site if site is not None else demo_site())
        devices = DeviceManager(registry, secrets_store, fake_clock)
        store = StateStore(fake_clock)
        publisher = RecordingPublisher()
        audit = AuditLog(repo, fake_clock)
        svc = ControlService(repo, devices, store, publisher, audit, fake_clock, **service_options)
        harness = Harness(fake_clock, repo, devices, store, publisher, audit, svc)
        made.append(harness)
        await svc.load()
        if start:
            await harness.start()
        return harness

    yield factory
    for harness in made:
        await harness.stop()
