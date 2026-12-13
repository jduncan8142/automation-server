"""Validation findings: the one shape every soft check reports in (architecture §4.5, §6.4).

:meth:`automation_server.core.model.SiteConfig.shape_issues`, ``core.validate.validate_site`` and the
runtime binding errors drivers report (``BindingErrorEvent``) all become :class:`Issue` objects, so the
CLI ``check``, seed import, ``ControlService.broken()`` and the admin dashboard read one structure
instead of parsing strings.

- ``Severity.ERROR`` with a ``control_id``: that control is broken ("Needs setup") at runtime, and seed
  import refuses the file.
- ``Severity.ERROR`` without a ``control_id`` (e.g. a panel placement problem): listed on the dashboard
  and refused by seed import; at runtime the offending piece (a mute pairing, a cap) is ignored.
- ``Severity.WARNING``: works, but someone should look. Never blocks a load or an import.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

__all__ = ["Issue", "Severity"]


class Severity(enum.StrEnum):
    ERROR = "error"  # the control (or placement) is unusable
    WARNING = "warning"  # works, but someone should look


@dataclass(frozen=True, slots=True)
class Issue:
    severity: Severity
    code: str
    """Stable machine-readable code, e.g. ``"no_command_binding"``, ``"unknown_device"``,
    ``"bad_address"``, ``"unknown_driver"``, ``"binding_error"``, ``"load_failed"``."""
    message: str
    """Human-readable, prefixed with what it is about (``"main.volume: ..."``)."""
    control_id: str | None = None
    option_key: str | None = None
    device_id: str | None = None
    panel_slug: str | None = None
    address: str | None = None

    @property
    def is_error(self) -> bool:
        return self.severity is Severity.ERROR
