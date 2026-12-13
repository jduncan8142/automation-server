"""Fixtures for the auth tests.

- ``fast_passwords``: :class:`Passwords` with a deliberately cheap Argon2id hasher (tests only).
- ``audit``: an in-memory recorder with the ``AuditLog.record`` signature.
- ``tick``: advance a :class:`FakeClock` from sync tests (no sleepers involved).
- ``panel_factory`` / ``main_panel``: panels created in the ``repo`` fixture's database.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

from automation_server.auth.passwords import Passwords
from automation_server.clock import FakeClock
from automation_server.core.model import ActorType, Panel, PanelAuthMode
from automation_server.db.repo import PanelRecord, Repo


def cheap_hasher() -> PasswordHash:
    """Argon2id with tiny parameters: fast enough for 100+ verifies in a test."""
    return PasswordHash((Argon2Hasher(memory_cost=1024, time_cost=1, parallelism=1),))


@pytest.fixture
def fast_passwords() -> Passwords:
    return Passwords("recommended", hasher=cheap_hasher())


@dataclass
class AuditRecorder:
    rows: list[dict[str, Any]] = field(default_factory=list)

    def record(
        self,
        action: str,
        *,
        actor_type: ActorType,
        actor_id: str | None = None,
        target: str | None = None,
        detail: Mapping[str, Any] | None = None,
        ip: str | None = None,
    ) -> None:
        self.rows.append(
            {
                "action": action,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "target": target,
                "detail": dict(detail or {}),
                "ip": ip,
            }
        )

    def actions(self) -> list[str]:
        return [row["action"] for row in self.rows]


@pytest.fixture
def audit() -> AuditRecorder:
    return AuditRecorder()


@pytest.fixture
def tick(fake_clock: FakeClock) -> Callable[[float], None]:
    """Advance the fake clock from a sync test."""

    def advance(seconds: float) -> None:
        asyncio.run(fake_clock.advance(seconds))

    return advance


def make_panel(
    repo: Repo,
    slug: str,
    *,
    mode: PanelAuthMode | None = None,
    cidrs: tuple[str, ...] = (),
) -> PanelRecord:
    repo.upsert_panel(Panel(slug=slug, name=slug.title(), auth_mode=mode, allowed_cidrs=cidrs))
    record = repo.get_panel_record(slug)
    assert record is not None
    return record


PanelFactory = Callable[..., PanelRecord]


@pytest.fixture
def panel_factory(repo: Repo) -> PanelFactory:
    """``panel_factory(slug, mode=None, cidrs=())`` → the stored :class:`PanelRecord`."""

    def factory(slug: str, *, mode: PanelAuthMode | None = None, cidrs: tuple[str, ...] = ()) -> PanelRecord:
        return make_panel(repo, slug, mode=mode, cidrs=cidrs)

    return factory


@pytest.fixture
def main_panel(panel_factory: PanelFactory) -> PanelRecord:
    return panel_factory("main")
