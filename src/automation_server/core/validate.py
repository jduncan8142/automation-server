"""Site validation → :class:`ValidationReport` (architecture §6.4).

**One validator, three callers** (architecture §4.5, §8.5):

- startup and admin save: ``ControlService.apply_site`` (``built=`` the manager's built drivers);
- ``automation-server check``: ``registry=`` + ``secrets=`` (drivers are *built*, never started);
- ``seed import`` / first-run import: ``seed.import_site`` refuses the file when ``not report.ok``.

Never raises for bad *data*: every problem becomes an :class:`Issue`, and a control with an error is
marked broken ("Needs setup") instead of stopping the server.

Checks (on top of the structural ones :class:`~automation_server.core.model.SiteConfig` guarantees:
binding devices and placement controls exist, ``max_level`` is in 0..1):

- :meth:`SiteConfig.shape_issues`: scene_group options, a command binding per option (or per
  level/mute control), mute pairings that point at a mute control, ``max_level`` only on levels,
  ``reassert_on`` devices that do not exist, and a placement's look filter (``options``) that is set on
  a non-scene_group or lists unknown keys (warning ``placement_options``);
- per device: its driver kind is registered (``unknown_driver``), its config validates against the
  driver's ``config_model`` (``bad_config``) and its secret resolves (``secret_missing`` — a *warning*,
  because secrets are provisioned per box, often after the seed is imported; at runtime the device then
  reports Health ERROR); ``health_from`` names another existing device (``bad_health_from``; a
  disabled one is a warning);
- per binding: a binding on a disabled device is a warning (``device_disabled``) — its address cannot be
  checked until the device is enabled again, which re-validates through ``ControlService`` (admin
  "Apply"); but a control (or scene option) whose **every** command binding is on a disabled device
  cannot be operated at all, which is an error (``command_device_disabled``, architecture §6.4 "device
  exists and is enabled"). Feedback-only bindings on a disabled device stay warnings (the seed's optional
  ``qlc_ws``: the control works, it just cannot be confirmed). The driver's capabilities include what the
  control kind needs for command bindings (``unsupported_capability``: RECALL / LEVEL / MUTE), a
  feedback-only binding on a device that can neither read nor push is a warning (``cannot_report``), and
  ``driver.check_address(address, kind)`` passes (``bad_address``);
- ``reassert_on`` devices are enabled (warning ``reassert_disabled`` otherwise), and ``reassert_on`` on a
  scene_group is ignored with a warning (``reassert_scene_group``): re-sending a recall would toggle an
  active QLC+ look off after every reconnect;
- clean look changes (warnings; a look still *works*, but choosing another one may leave it running):
  the same device address is a look of two scene groups (``shared_look_address``: exclusivity is per
  control, so choosing a look in one group never stops it in the other); a scene group's looks are
  sent to several devices and not every look is on each (``looks_span_devices``: a recall only stops
  the looks on its own device); and once per scene group whose command driver ignores the look group,
  the driver's ``recall_group_note`` (``look_group_ignored``; ``qlcplus.osc``: every look, hidden ones
  included, must be a Toggle button in one QLC+ Solo Frame). Whether one look is *part of* another (a
  scene inside a Collection or Chaser look, which a stop would cut out of the new look) is not known
  from the configuration and is not checked.

Driver-level checks need a driver instance. ``built`` supplies the running ones; otherwise drivers are
built from ``registry`` exactly like ``DeviceManager.build`` (driver ``__init__`` never touches the
event loop) but **without resolving the secret into the instance**. With neither, only the data checks
run. Devices that cannot be built are reported once at device level; their bindings are not checked
further.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Final

from automation_server.auth.secrets import InvalidSecretRef, SecretNotFound
from automation_server.core.issues import Issue, Severity
from automation_server.core.model import Binding, Control, ControlKind, Device, SiteConfig
from automation_server.drivers.base import AddressKind, Capability, DriverConfigError
from automation_server.drivers.manager import UnknownDriverKind, build_driver

if TYPE_CHECKING:
    from automation_server.auth.secrets import SecretStore
    from automation_server.drivers.base import Driver
    from automation_server.drivers.registry import DriverRegistry

__all__ = ["ADDRESS_KIND", "REQUIRED_CAPABILITY", "Issue", "Severity", "ValidationReport", "validate_site"]

ADDRESS_KIND: Final[Mapping[ControlKind, AddressKind]] = {
    ControlKind.SCENE_GROUP: AddressKind.RECALL,
    ControlKind.LEVEL: AddressKind.LEVEL,
    ControlKind.MUTE: AddressKind.MUTE,
}
"""The address kind every binding of a control kind is checked (and watched) as."""

REQUIRED_CAPABILITY: Final[Mapping[ControlKind, Capability]] = {
    ControlKind.SCENE_GROUP: Capability.RECALL,
    ControlKind.LEVEL: Capability.LEVEL,
    ControlKind.MUTE: Capability.MUTE,
}
"""What a command binding's driver must support for each control kind (architecture §6.2)."""

_CAN_REPORT: Final = Capability.READ | Capability.SUBSCRIBE


@dataclass(slots=True)
class ValidationReport:
    issues: list[Issue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when there are no errors (warnings allowed)."""
        return not self.errors

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity is Severity.ERROR]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.severity is Severity.WARNING]

    def broken_controls(self) -> dict[str, str]:
        """Control id → first error message, for every control with an error."""
        broken: dict[str, str] = {}
        for issue in self.errors:
            if issue.control_id is not None:
                broken.setdefault(issue.control_id, issue.message)
        return broken

    def for_device(self, device_id: str) -> list[Issue]:
        """Issues about one device (device-level and binding-level)."""
        return [i for i in self.issues if i.device_id == device_id]

    def add(self, issue: Issue) -> None:
        self.issues.append(issue)

    def extend(self, issues: Iterable[Issue]) -> None:
        self.issues.extend(issues)


def validate_site(
    site: SiteConfig,
    *,
    registry: DriverRegistry | None = None,
    secrets: SecretStore | None = None,
    built: Mapping[str, Driver] | None = None,
) -> ValidationReport:
    """Validate ``site``.

    - ``built``: drivers already built by the ``DeviceManager``, keyed by device id (startup, reload);
    - ``registry`` + ``secrets``: build (never start) drivers for the driver-level checks (``check``,
      seed import);
    - neither: only the data-only checks run.
    """
    report = ValidationReport()
    report.extend(site.shape_issues())
    devices = site.devices_by_id()
    drivers = _drivers(site, report, registry=registry, secrets=secrets, built=built or {})
    _check_health_from(site, devices, report)
    _check_bindings(site, devices, drivers, report)
    _check_reassert(site, devices, report)
    _check_look_groups(site, devices, drivers, report)
    return report


# --------------------------------------------------------------------------- devices
def _drivers(
    site: SiteConfig,
    report: ValidationReport,
    *,
    registry: DriverRegistry | None,
    secrets: SecretStore | None,
    built: Mapping[str, Driver],
) -> dict[str, Driver]:
    """Driver instances for the enabled devices that have one (built, or probed from the registry)."""
    drivers: dict[str, Driver] = {}
    for device in site.devices:
        if not device.enabled:
            continue
        driver = built.get(device.id)
        if driver is None and registry is not None:
            driver = _probe(device, registry, secrets, report)
        if driver is not None:
            drivers[device.id] = driver
    return drivers


def _probe(
    device: Device, registry: DriverRegistry, secrets: SecretStore | None, report: ValidationReport
) -> Driver | None:
    """Build ``device``'s driver for checking only; report what prevents it."""
    if device.secret is not None and secrets is not None:
        try:
            secrets.resolve(device.secret)  # presence only; the value is discarded at once
        except (InvalidSecretRef, SecretNotFound) as exc:
            report.add(
                Issue(
                    Severity.WARNING,
                    "secret_missing",
                    f"device {device.id!r}: {exc}",
                    device_id=device.id,
                )
            )
    try:
        return build_driver(registry, device, secrets=None, resolve_secret=False)
    except UnknownDriverKind as exc:
        code, message = "unknown_driver", str(exc)
    except DriverConfigError as exc:
        code, message = "bad_config", str(exc)
    report.add(Issue(Severity.ERROR, code, f"device {device.id!r}: {message}", device_id=device.id))
    return None


def _check_health_from(site: SiteConfig, devices: Mapping[str, Device], report: ValidationReport) -> None:
    for device in site.devices:
        ref = device.config.get("health_from")
        if ref is None:
            continue
        where = f"device {device.id!r}: health_from"
        if not isinstance(ref, str) or ref == device.id:
            report.add(
                Issue(
                    Severity.ERROR,
                    "bad_health_from",
                    f"{where} must name another device",
                    device_id=device.id,
                )
            )
        elif ref not in devices:
            report.add(
                Issue(
                    Severity.ERROR,
                    "bad_health_from",
                    f"{where} refers to unknown device {ref!r}",
                    device_id=device.id,
                )
            )
        elif not devices[ref].enabled:
            report.add(
                Issue(
                    Severity.WARNING,
                    "health_from_disabled",
                    f"{where} refers to disabled device {ref!r}",
                    device_id=device.id,
                )
            )


# --------------------------------------------------------------------------- bindings
def _binding_issue(
    severity: Severity,
    code: str,
    message: str,
    *,
    control: Control,
    option_key: str | None,
    binding: Binding,
) -> Issue:
    where = control.id + (f" option {option_key!r}" if option_key else "")
    return Issue(
        severity,
        code,
        f"{where}: {message}",
        control_id=control.id,
        option_key=option_key,
        device_id=binding.device,
        address=binding.address,
    )


def _check_bindings(
    site: SiteConfig,
    devices: Mapping[str, Device],
    drivers: Mapping[str, Driver],
    report: ValidationReport,
) -> None:
    for control in site.controls:
        address_kind = ADDRESS_KIND[control.kind]
        needed = REQUIRED_CAPABILITY[control.kind]
        for option_key, binding in control.iter_bindings():
            issue = partial(_binding_issue, control=control, option_key=option_key, binding=binding)
            device = devices.get(binding.device)
            if device is None:  # structurally impossible; kept so a bad model never crashes the check
                message = f"binding refers to unknown device {binding.device!r}"
                report.add(issue(Severity.ERROR, "unknown_device", message))
                continue
            if not device.enabled:
                message = f"device {device.id!r} is disabled"
                report.add(issue(Severity.WARNING, "device_disabled", message))
                continue
            driver = drivers.get(binding.device)
            if driver is None:
                continue  # unbuildable devices are reported once, at device level
            capabilities = driver.capabilities
            if binding.sends and needed not in capabilities:
                message = (
                    f"{driver.kind} device {device.id!r} cannot {address_kind} "
                    f"(needed by a {control.kind} command binding)"
                )
                report.add(issue(Severity.ERROR, "unsupported_capability", message))
            if not binding.sends and not capabilities & _CAN_REPORT:
                message = f"{driver.kind} device {device.id!r} can neither read nor report state"
                report.add(issue(Severity.WARNING, "cannot_report", message))
            try:
                driver.check_address(binding.address, address_kind)
            except Exception as exc:  # InvalidAddress, or a driver bug: either way unusable
                message = str(exc) or f"invalid address {binding.address!r}"
                report.add(issue(Severity.ERROR, "bad_address", message))
        _check_disabled_commands(control, devices, report)


def _check_disabled_commands(
    control: Control, devices: Mapping[str, Device], report: ValidationReport
) -> None:
    """Error for a control (or scene option) whose every command binding is on a disabled device."""
    senders: dict[str | None, list[Binding]] = {}
    for option_key, binding in control.iter_bindings():
        if binding.sends:
            senders.setdefault(option_key, []).append(binding)
    for option_key, bindings in senders.items():
        disabled = sorted(
            {b.device for b in bindings if (d := devices.get(b.device)) is not None and not d.enabled}
        )
        if not disabled or len(disabled) < len({b.device for b in bindings}):
            continue
        where = control.id + (f" option {option_key!r}" if option_key else "")
        names = ", ".join(repr(d) for d in disabled)
        report.add(
            Issue(
                Severity.ERROR,
                "command_device_disabled",
                f"{where}: every command binding is on a disabled device ({names})",
                control_id=control.id,
                option_key=option_key,
                device_id=disabled[0],
            )
        )


def _check_reassert(site: SiteConfig, devices: Mapping[str, Device], report: ValidationReport) -> None:
    for control in site.controls:
        if control.params.reassert_on and control.kind is ControlKind.SCENE_GROUP:
            report.add(
                Issue(
                    Severity.WARNING,
                    "reassert_scene_group",
                    f"{control.id}: reassert_on is ignored for scene groups "
                    "(re-sending a recall can toggle an active look off)",
                    control_id=control.id,
                )
            )
            continue
        for device_id in control.params.reassert_on:
            device = devices.get(device_id)
            if device is not None and not device.enabled:
                report.add(
                    Issue(
                        Severity.WARNING,
                        "reassert_disabled",
                        f"{control.id}: reassert_on device {device_id!r} is disabled; "
                        "nothing will trigger the re-send",
                        control_id=control.id,
                        device_id=device_id,
                    )
                )


# --------------------------------------------------------------------------- clean look changes
def _check_look_groups(
    site: SiteConfig, devices: Mapping[str, Device], drivers: Mapping[str, Driver], report: ValidationReport
) -> None:
    """Warnings for scene-group setups where choosing a look may leave another one running."""
    groups = [c for c in site.controls if c.kind is ControlKind.SCENE_GROUP]
    owners: dict[tuple[str, str], list[str]] = {}
    for control in groups:
        for option_key, binding in control.iter_bindings():
            if option_key is not None and binding.sends:
                ids = owners.setdefault((binding.device, binding.address), [])
                if control.id not in ids:
                    ids.append(control.id)
    for (device_id, address), ids in owners.items():
        if len(ids) < 2:
            continue
        report.add(
            Issue(
                Severity.WARNING,
                "shared_look_address",
                f"{device_id} {address} is a look of {len(ids)} scene groups ({', '.join(ids)}): choosing a "
                "look in one never stops it in the other; use one scene group with a look filter instead",
                control_id=ids[0],
                device_id=device_id,
                address=address,
            )
        )
    for control in groups:
        per_option = [
            {
                b.device
                for b in option.bindings
                if b.sends and (d := devices.get(b.device)) is not None and d.enabled
            }
            for option in control.options
        ]
        per_option = [found for found in per_option if found]
        spread = set().union(*per_option) if per_option else set()
        if len(spread) > 1 and any(found != spread for found in per_option):
            report.add(
                Issue(
                    Severity.WARNING,
                    "looks_span_devices",
                    f"{control.id}: its looks are sent to several devices ({', '.join(sorted(spread))}) "
                    "and not every look is on each: a recall only stops the looks on its own device",
                    control_id=control.id,
                )
            )
        if len(control.options) < 2:
            continue
        notes = sorted(
            {
                note
                for _, binding in control.iter_bindings()
                if binding.sends
                and (driver := drivers.get(binding.device)) is not None
                and isinstance(note := getattr(driver, "recall_group_note", ""), str)
                and note
            }
        )
        if notes:
            report.add(Issue(Severity.WARNING, "look_group_ignored", f"{control.id}: {' / '.join(notes)}",
                             control_id=control.id))  # fmt: skip
