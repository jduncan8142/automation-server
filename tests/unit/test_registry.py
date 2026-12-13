"""Driver registry: lazy built-ins, entry points, kind checks."""

from __future__ import annotations

from importlib.metadata import EntryPoint
from typing import ClassVar

import pytest

from automation_server.drivers.base import BaseDriver, Capability, Driver
from automation_server.drivers.registry import BUILTIN_DRIVERS, DriverRegistry, UnknownDriver, load_registry


class AcmeDriver(BaseDriver):
    kind: ClassVar[str] = "acme.console"
    base_capabilities: ClassVar[Capability] = Capability.LEVEL


def test_builtins_load_lazily_and_satisfy_the_protocol() -> None:
    registry = load_registry(include_entry_points=False)
    assert registry.kinds() == sorted(BUILTIN_DRIVERS)
    for kind in BUILTIN_DRIVERS:
        cls = registry.get(kind)
        assert cls.kind == kind
        instance = cls(f"dev-{kind.replace('.', '-')}", cls.config_model.model_construct())  # type: ignore[call-arg]
        assert isinstance(instance, Driver)


def test_unknown_kind() -> None:
    with pytest.raises(UnknownDriver):
        DriverRegistry().get("nope")


def test_bad_targets() -> None:
    registry = DriverRegistry({"broken": "automation_server.drivers.nope:Thing", "notclass": "math:pi"})
    with pytest.raises(UnknownDriver, match="failed to load"):
        registry.get("broken")
    with pytest.raises(UnknownDriver, match="not a class"):
        registry.get("notclass")


def test_kind_mismatch_is_rejected() -> None:
    registry = DriverRegistry({"other.kind": AcmeDriver})
    with pytest.raises(UnknownDriver, match="declares kind"):
        registry.get("other.kind")


def test_entry_points_extend_but_never_replace_builtins() -> None:
    eps = [
        EntryPoint(name="acme.console", value=f"{__name__}:AcmeDriver", group="automation_server.drivers"),
        EntryPoint(name="x32.osc", value=f"{__name__}:AcmeDriver", group="automation_server.drivers"),
    ]
    registry = load_registry(include_entry_points=False, extra=eps)
    assert registry.get("acme.console") is AcmeDriver
    assert registry.get("x32.osc").__name__ == "X32Driver"


def test_register_rejects_duplicates() -> None:
    registry = DriverRegistry({"acme.console": AcmeDriver})
    with pytest.raises(ValueError):
        registry.register("acme.console", AcmeDriver)
    registry.register("acme.console", AcmeDriver, replace=True)
    assert "acme.console" in registry and len(registry) == 1
