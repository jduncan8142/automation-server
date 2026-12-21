"""Driver kind → class lookup (architecture §5.2).

Built-in kinds map to lazy ``"module:Class"`` strings so that importing the registry never imports
every driver (and a broken optional driver cannot stop the server from starting). White-label
deployments add drivers through the ``automation_server.drivers`` entry-point group::

    [project.entry-points."automation_server.drivers"]
    "acme.console" = "acme_driver:AcmeConsoleDriver"

Entry points cannot replace a built-in kind.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Iterable, Mapping
from importlib.metadata import EntryPoint, entry_points
from typing import cast

from automation_server.drivers.base import Driver

__all__ = ["BUILTIN_DRIVERS", "ENTRY_POINT_GROUP", "DriverRegistry", "UnknownDriver", "load_registry"]

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "automation_server.drivers"

BUILTIN_DRIVERS: Mapping[str, str] = {
    "x32.osc": "automation_server.drivers.x32:X32Driver",
    "qlcplus.ws": "automation_server.drivers.qlcplus.ws:QlcWsDriver",
    "qlcplus.osc": "automation_server.drivers.qlcplus.osc:QlcOscDriver",
    "shelly.rpc": "automation_server.drivers.shelly:ShellyDriver",
    "sim": "automation_server.drivers.sim:SimDriver",
}
"""``show.conductor`` stays unregistered until a show controller has an API (see drivers/conductor.py)."""

DriverTarget = str | EntryPoint | type[Driver]


class UnknownDriver(LookupError):
    """No driver is registered for a kind, or its class could not be loaded."""


def _import_target(spec: str) -> object:
    module_name, sep, attr = spec.partition(":")
    if not sep or not module_name or not attr:
        raise ValueError(f"driver target must look like 'package.module:Class', got {spec!r}")
    obj: object = importlib.import_module(module_name)
    for part in attr.split("."):
        obj = getattr(obj, part)
    return obj


class DriverRegistry:
    """Maps driver kinds to classes, importing each lazily on first use."""

    def __init__(self, targets: Mapping[str, DriverTarget] | None = None) -> None:
        self._targets: dict[str, DriverTarget] = dict(targets or {})
        self._loaded: dict[str, type[Driver]] = {}

    def __contains__(self, kind: object) -> bool:
        return kind in self._targets

    def __len__(self) -> int:
        return len(self._targets)

    def kinds(self) -> list[str]:
        return sorted(self._targets)

    def register(self, kind: str, target: DriverTarget, *, replace: bool = False) -> None:
        if kind in self._targets and not replace:
            raise ValueError(f"driver kind {kind!r} is already registered")
        self._targets[kind] = target
        self._loaded.pop(kind, None)

    def get(self, kind: str) -> type[Driver]:
        """The driver class for ``kind`` (imported on first call). Raises :class:`UnknownDriver`."""
        if kind in self._loaded:
            return self._loaded[kind]
        try:
            target = self._targets[kind]
        except KeyError:
            raise UnknownDriver(f"no driver registered for kind {kind!r}") from None
        try:
            if isinstance(target, str):
                obj = _import_target(target)
            elif isinstance(target, EntryPoint):
                obj = target.load()
            else:
                obj = target
        except Exception as exc:
            raise UnknownDriver(f"driver {kind!r} failed to load: {exc}") from exc
        if not isinstance(obj, type):
            raise UnknownDriver(f"driver {kind!r} target is not a class: {obj!r}")
        declared = getattr(obj, "kind", None)
        if declared != kind:
            raise UnknownDriver(f"driver class {obj.__qualname__} declares kind {declared!r}, not {kind!r}")
        cls = cast(type[Driver], obj)
        self._loaded[kind] = cls
        return cls


def load_registry(
    *, include_entry_points: bool = True, extra: Iterable[EntryPoint] | None = None
) -> DriverRegistry:
    """Built-in drivers plus any ``automation_server.drivers`` entry points."""
    registry = DriverRegistry(BUILTIN_DRIVERS)
    eps: list[EntryPoint] = []
    if include_entry_points:
        eps.extend(entry_points(group=ENTRY_POINT_GROUP))
    if extra is not None:
        eps.extend(extra)
    for ep in eps:
        if ep.name in BUILTIN_DRIVERS:
            log.warning("ignoring entry point %r: it would replace the built-in driver kind", ep.name)
            continue
        if ep.name in registry:
            log.warning("ignoring duplicate driver entry point %r (%s)", ep.name, ep.value)
            continue
        registry.register(ep.name, ep)
    return registry
