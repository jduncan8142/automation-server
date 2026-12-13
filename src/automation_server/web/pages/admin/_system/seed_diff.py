"""What a seed import would change: devices, controls and panels added / changed / removed.

Identity follows ``Repo.replace_site``: devices and controls by id, panels by slug (a panel that keeps
its slug keeps its id, so its paired kiosks survive; a removed panel loses them). Changed entries name
the fields that differ (``config.host``, ``params.hard_max``, ``main layout``...) with their old and new
values (seeds never hold secret values, so showing them is safe), compared on the models' JSON dumps, so
a seed that only reorders TOML keys is "no changes".

**Security-relevant changes** (:attr:`SiteDiff.risks`) need an explicit acknowledgement before the
import: a panel whose effective access mode becomes ``open`` (its own ``auth_mode`` or the site default),
a panel whose ``allowed_cidrs`` gain networks (very wide prefixes are called out), a device that holds a
``secret`` reference and changes driver or endpoint (``config.host`` / ``port`` / ``url``) or is added —
the driver would send that secret to the new endpoint — and a removed panel (its kiosks are un-paired).
:meth:`SiteDiff.audit_detail` gives the from/to values of exactly those fields for the audit row.

:func:`fingerprint` identifies a site configuration; the import form carries the fingerprint of the
configuration the preview was computed against, so a confirm after someone else changed the site is
refused instead of silently applying a stale diff.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from pydantic import BaseModel

from automation_server.core.model import Control, Device, Panel, PanelAuthMode, Section, SiteConfig
from automation_server.db.seed import dumps_seed

__all__ = ["Change", "FieldChange", "SiteDiff", "diff_sites", "fingerprint"]

ChangeKind = Literal["added", "changed", "removed"]
_ORDER: dict[str, int] = {"added": 0, "changed": 1, "removed": 2}
_NESTED = frozenset({"config", "params", "settings"})
ENDPOINT_FIELDS: Final = frozenset({"driver", "config.host", "config.port", "config.url"})
"""Device fields that decide where a driver connects (and so where its secret goes)."""
PANEL_AUTH_FIELDS: Final = frozenset({"auth_mode", "allowed_cidrs"})
_MAX_VALUE: Final = 60


@dataclass(frozen=True, slots=True)
class FieldChange:
    name: str
    old: Any
    new: Any

    def text(self, value: Any) -> str:
        """A value for the preview: compact JSON, cut at 60 characters; ``—`` for none."""
        if value is None:
            return "—"
        text = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"), default=str)
        return text if len(text) <= _MAX_VALUE else text[: _MAX_VALUE - 1] + "…"


@dataclass(frozen=True, slots=True)
class Change:
    kind: ChangeKind
    ident: str
    label: str
    changes: tuple[FieldChange, ...] = ()

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.changes)


@dataclass(frozen=True, slots=True)
class SiteDiff:
    devices: tuple[Change, ...]
    controls: tuple[Change, ...]
    panels: tuple[Change, ...]
    risks: tuple[str, ...] = ()
    """Security-relevant changes that need an acknowledgement (see the module docstring)."""
    sensitive: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None

    @property
    def empty(self) -> bool:
        return not (self.devices or self.controls or self.panels)

    def groups(self) -> tuple[tuple[str, tuple[Change, ...]], ...]:
        return (("Devices", self.devices), ("Controls", self.controls), ("Panels", self.panels))

    def counts(self) -> dict[str, int]:
        """``{"added": n, "changed": n, "removed": n}`` over all three groups."""
        out = {"added": 0, "changed": 0, "removed": 0}
        for _, changes in self.groups():
            for change in changes:
                out[change.kind] += 1
        return out

    def removed_panels(self) -> list[str]:
        return [c.ident for c in self.panels if c.kind == "removed"]

    def auth_changed_panels(self) -> list[str]:
        """Kept panels whose ``auth_mode`` or ``allowed_cidrs`` change (their kiosks re-authorize)."""
        return [c.ident for c in self.panels if c.kind == "changed" and PANEL_AUTH_FIELDS & set(c.fields)]

    def audit_detail(self) -> dict[str, Any]:
        """From/to values of panel access fields and device endpoints, for the ``seed_imported`` row."""
        return {group: dict(entries) for group, entries in (self.sensitive or {}).items() if entries}


def fingerprint(site: SiteConfig) -> str:
    """A short digest of a site configuration (its canonical seed TOML)."""
    return hashlib.sha256(dumps_seed(site, header=False).encode("utf-8")).hexdigest()[:32]


def _dump(model: BaseModel, exclude: set[str]) -> dict[str, Any]:
    return model.model_dump(mode="json", exclude=exclude)


def _field_changes(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[FieldChange]:
    fields: list[FieldChange] = []
    for key in sorted(old.keys() | new.keys()):
        a, b = old.get(key), new.get(key)
        if a == b:
            continue
        if key in _NESTED and isinstance(a, Mapping) and isinstance(b, Mapping):
            fields.extend(
                FieldChange(f"{key}.{sub}", a.get(sub), b.get(sub))
                for sub in sorted(a.keys() | b.keys())
                if a.get(sub) != b.get(sub)
            )
        else:
            fields.append(FieldChange(key, a, b))
    return fields


def _device_fields(old: Device, new: Device) -> list[FieldChange]:
    return _field_changes(_dump(old, {"id"}), _dump(new, {"id"}))


def _control_fields(old: Control, new: Control) -> list[FieldChange]:
    return _field_changes(_dump(old, {"id"}), _dump(new, {"id"}))


def _panel_fields(old: Panel, new: Panel) -> list[FieldChange]:
    fields = _field_changes(_dump(old, {"slug", "placements"}), _dump(new, {"slug", "placements"}))
    for section in Section:
        before = [p.model_dump(mode="json") for p in old.section(section)]
        after = [p.model_dump(mode="json") for p in new.section(section)]
        if before != after:
            fields.append(FieldChange(f"{section.value} layout", None, None))
    return fields


def _diff[T](
    old: Iterable[T],
    new: Iterable[T],
    key: Callable[[T], str],
    label: Callable[[T], str],
    fields: Callable[[T, T], list[FieldChange]],
) -> tuple[Change, ...]:
    before = {key(item): item for item in old}
    after = {key(item): item for item in new}
    changes: list[Change] = []
    for ident, item in after.items():
        if ident not in before:
            changes.append(Change("added", ident, label(item)))
        else:
            changed = fields(before[ident], item)
            if changed:
                changes.append(Change("changed", ident, label(item), tuple(changed)))
    changes.extend(
        Change("removed", ident, label(item)) for ident, item in before.items() if ident not in after
    )
    return tuple(sorted(changes, key=lambda c: (_ORDER[c.kind], c.ident)))


# --------------------------------------------------------------------------- security review
def _wide(cidr: str) -> bool:
    """``0.0.0.0/0``, ``10.0.0.0/8``: fewer than 16 (IPv4) or 48 (IPv6) network bits."""
    try:
        network = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return False
    return network.prefixlen < (16 if network.version == 4 else 48)


def _endpoint(device: Device) -> dict[str, Any]:
    """The :data:`ENDPOINT_FIELDS` of a device."""
    return {
        name: device.driver if name == "driver" else device.config.get(name.removeprefix("config."))
        for name in sorted(ENDPOINT_FIELDS)
    }


def _review(
    old: SiteConfig, new: SiteConfig, site_mode: PanelAuthMode | None
) -> tuple[list[str], dict[str, dict[str, dict[str, Any]]]]:
    """``(risks, sensitive from/to values)`` of replacing ``old`` with ``new``."""
    risks: list[str] = []
    sensitive: dict[str, dict[str, dict[str, Any]]] = {"panels": {}, "devices": {}}
    old_panels = {p.slug: p for p in old.panels}
    for panel in new.panels:
        before = old_panels.get(panel.slug)
        name = f"{panel.name} ({panel.slug})"
        mode_now = panel.auth_mode or site_mode
        mode_was = (before.auth_mode or site_mode) if before is not None else None
        if mode_now is PanelAuthMode.OPEN and (before is None or mode_was is not PanelAuthMode.OPEN):
            risks.append(f"{name} becomes open: anyone on the network can use it without pairing.")
        gained = sorted(set(panel.allowed_cidrs) - set(before.allowed_cidrs if before else ()))
        if gained:
            wide = [c for c in gained if _wide(c)]
            risks.append(
                f"{name} allows new networks: {', '.join(gained)}"
                + (f" (very wide: {', '.join(wide)})." if wide else ".")
            )
        if before is not None:
            fields = {
                field: {"from": getattr(before, field), "to": getattr(panel, field)}
                for field in sorted(PANEL_AUTH_FIELDS)
                if getattr(before, field) != getattr(panel, field)
            }
            if fields:
                sensitive["panels"][panel.slug] = json.loads(json.dumps(fields, default=str))
    removed = [p for slug, p in old_panels.items() if slug not in {q.slug for q in new.panels}]
    risks.extend(f"{p.name} ({p.slug}) is removed: its kiosks are un-paired." for p in removed)
    old_devices = {d.id: d for d in old.devices}
    for device in new.devices:
        before_device = old_devices.get(device.id)
        if before_device is None:
            if device.secret:
                where = next((str(v) for v in _endpoint(device).values() if v and v != device.driver), "")
                risks.append(
                    f"New device {device.name} ({device.id}) uses the stored secret {device.secret!r}"
                    + (f" and connects to {where}." if where else ".")
                )
            continue
        old_end, new_end = _endpoint(before_device), _endpoint(device)
        moved = {k: {"from": old_end[k], "to": new_end[k]} for k in old_end if old_end[k] != new_end[k]}
        if moved:
            sensitive["devices"][device.id] = moved
            secret = device.secret or before_device.secret
            if secret:
                changes = ", ".join(f"{k} {v['from']} → {v['to']}" for k, v in moved.items())
                risks.append(
                    f"{device.name} ({device.id}) sends its secret {secret!r} to a changed endpoint: "
                    f"{changes}."
                )
    return risks, sensitive


def diff_sites(old: SiteConfig, new: SiteConfig, *, site_mode: PanelAuthMode | None = None) -> SiteDiff:
    """What replacing ``old`` with ``new`` would change; ``site_mode`` is the site default panel access
    (``panel.auth_mode``), needed to tell which panels become open."""
    risks, sensitive = _review(old, new, site_mode)
    return SiteDiff(
        devices=_diff(old.devices, new.devices, lambda d: d.id, lambda d: d.name, _device_fields),
        controls=_diff(old.controls, new.controls, lambda c: c.id, lambda c: c.label, _control_fields),
        panels=_diff(old.panels, new.panels, lambda p: p.slug, lambda p: p.name, _panel_fields),
        risks=tuple(risks),
        sensitive=sensitive,
    )
