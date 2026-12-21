"""The repository: the **only** module that issues SQL (architecture §3, §8).

Every method is synchronous and runs one transaction. Async callers must use
``await anyio.to_thread.run_sync(repo.method, ...)``; the control hot path never touches the DB.

Return values are immutable records (dataclasses) or :mod:`automation_server.core.model` objects —
never ORM rows — so callers can keep them across threads and after the session closes. Secret-ish
fields (password/PIN/token hashes) are excluded from ``repr`` so they never land in logs.

Site configuration (devices, controls with options and bindings, panels with placements) goes in and
out as :class:`~automation_server.core.model.SiteConfig` pieces. :meth:`Repo.replace_site` updates in
place by identity (device id, control id, panel slug), so panel ids — and therefore pairing tokens,
PIN overrides and pairing codes — survive a ``seed import --replace`` for panels that still exist.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Final

from sqlalchemy import case, func, literal_column, or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, delete, select, update

from automation_server.clock import Clock, SystemClock, parse_iso, utc_iso
from automation_server.core.model import (
    OPTION_KEY_RE,
    ActorType,
    Binding,
    BindingRole,
    ConfirmMode,
    Control,
    ControlKind,
    ControlParams,
    Device,
    Option,
    Panel,
    PanelAuthMode,
    Placement,
    Section,
    SiteConfig,
    Theme,
)
from automation_server.core.schedules import Schedule
from automation_server.db.engine import Database
from automation_server.db.tables import (
    ApiTokenRow,
    AuditLogRow,
    BindingRow,
    ControlMemoryRow,
    ControlOptionRow,
    ControlRow,
    DeviceRow,
    PairingCodeRow,
    PanelControlRow,
    PanelRow,
    PanelTokenRow,
    PinRow,
    ScheduleRow,
    SessionRow,
    SettingRow,
    UserRow,
)

__all__ = [
    "DEFAULT_SETTINGS",
    "ApiTokenRecord",
    "AuditRecord",
    "ConflictError",
    "NotFoundError",
    "PairingCodeRecord",
    "PanelRecord",
    "PanelTokenRecord",
    "PinRecord",
    "Repo",
    "RepoError",
    "ScheduleFields",
    "SessionRecord",
    "UserRecord",
]

DEFAULT_SETTINGS: Final[Mapping[str, Any]] = {
    "panel.auth_mode": "pairing",
    "panel.dim_after_s": 120,
    "panel.idle_return_s": 300,
    "elevation.idle_s": 120,
    "elevation.absolute_s": 900,
    "pin.length": 6,
    "pin.free_attempts": 4,
    "audit.retention_days": 180,
}
"""Site settings (architecture §8.4). Stored rows override these; unknown keys are allowed."""

SETTING_BOUNDS: Final[Mapping[str, tuple[int, int]]] = {
    "panel.dim_after_s": (5, 86_400),
    "panel.idle_return_s": (5, 86_400),
    "elevation.idle_s": (10, 3600),
    "elevation.absolute_s": (10, 3600),
    "pin.length": (4, 8),
    "pin.free_attempts": (1, 10),
    "audit.retention_days": (1, 3650),
}
"""Inclusive bounds for integer settings, so a setting can never switch off the hardening it tunes
(a 1-digit PIN, unlimited free PIN attempts, an elevation that never ends)."""

ROLES: Final = frozenset({"admin", "operator"})

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- errors
class RepoError(Exception):
    """Base class for repository errors."""


class NotFoundError(RepoError, LookupError):
    """The referenced row does not exist."""


class ConflictError(RepoError):
    """A uniqueness or foreign-key constraint refused the change (e.g. duplicate username,
    deleting a device that bindings still use)."""


# --------------------------------------------------------------------------- records
@dataclass(frozen=True, slots=True)
class UserRecord:
    id: int
    username: str
    display_name: str | None
    role: str
    pw_hash: str = field(repr=False)
    active: bool
    consecutive_failures: int
    created_at: datetime
    updated_at: datetime
    last_login_at: datetime | None
    password_changed_at: datetime | None


@dataclass(frozen=True, slots=True)
class SessionRecord:
    sid_hash: str = field(repr=False)
    user_id: int
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    ip: str | None
    user_agent: str | None


@dataclass(frozen=True, slots=True)
class PanelRecord:
    """A panel row without its placements (what auth code needs: the integer id)."""

    id: int
    slug: str
    name: str
    theme: Theme
    auth_mode: PanelAuthMode | None
    allowed_cidrs: tuple[str, ...]
    settings: Mapping[str, Any]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class PanelTokenRecord:
    id: str
    panel_id: int
    secret_hash: str = field(repr=False)
    created_at: datetime
    last_seen_at: datetime | None
    last_ip: str | None
    user_agent: str | None
    revoked_at: datetime | None

    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None


@dataclass(frozen=True, slots=True)
class PairingCodeRecord:
    code_hash: str = field(repr=False)
    panel_id: int
    created_by: int | None
    expires_at: datetime
    used_at: datetime | None


@dataclass(frozen=True, slots=True)
class PinRecord:
    id: int
    scope: str
    panel_id: int | None
    label: str
    pin_hash: str = field(repr=False)
    created_at: datetime
    rotated_at: datetime | None


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """One audit row. ``id`` is None until inserted."""

    ts: datetime
    actor_type: ActorType
    action: str
    actor_id: str | None = None
    target: str | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)
    ip: str | None = None
    id: int | None = None


@dataclass(frozen=True, slots=True)
class ApiTokenRecord:
    id: str
    label: str
    secret_hash: str = field(repr=False)
    scopes: tuple[str, ...]
    created_by: int | None
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


@dataclass(frozen=True, slots=True)
class ScheduleFields:
    """What an admin edits on a schedule (``core.schedules``); validated by the caller."""

    name: str
    enabled: bool
    control_id: str
    value: str | bool
    repeat: str
    at_time: time
    on_date: date | None = None
    days: frozenset[int] = frozenset()
    start_date: date | None = None
    end_date: date | None = None


class _Unset:
    __slots__ = ()

    def __repr__(self) -> str:
        return "UNSET"


UNSET: Final = _Unset()


# --------------------------------------------------------------------------- helpers
def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _loads(value: str | None, default: Any = None) -> Any:
    if value is None or value == "":
        return default
    return json.loads(value)


def _placement_options(raw: str | None, where: str) -> tuple[str, ...] | None:
    """A placement's stored look filter (``panel_controls.options``): a JSON list of option keys, NULL
    = every option. A malformed value (or an empty list) is logged and read as ``()`` — the
    fail-closed marker: the placement shows no look and grants none ("Needs setup",
    :meth:`~automation_server.core.model.Placement.shown_options`) — never as "every look" and never
    as an error: one bad row must not stop ``load_site`` nor reveal hidden looks. Unknown keys stay
    (``shape_issues`` reports them)."""
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        value = None
    if (
        isinstance(value, list)
        and value
        and all(isinstance(k, str) and OPTION_KEY_RE.fullmatch(k) for k in value)
    ):
        return tuple(value)
    log.warning("%s: malformed look filter %r: showing no look until it is set again", where, raw[:80])
    return ()


def _id(value: int | None) -> int:
    if value is None:
        raise RepoError("row has no primary key yet (flush before reading it)")
    return value


def _dt(value: str | None) -> datetime | None:
    return None if value is None else parse_iso(value)


def _req_dt(value: str) -> datetime:
    return parse_iso(value)


def _user(row: UserRow) -> UserRecord:
    return UserRecord(
        id=_id(row.id),
        username=row.username,
        display_name=row.display_name,
        role=row.role,
        pw_hash=row.pw_hash,
        active=bool(row.active),
        consecutive_failures=row.consecutive_failures,
        created_at=_req_dt(row.created_at),
        updated_at=_req_dt(row.updated_at),
        last_login_at=_dt(row.last_login_at),
        password_changed_at=_dt(row.password_changed_at),
    )


def _session(row: SessionRow) -> SessionRecord:
    return SessionRecord(
        sid_hash=row.sid_hash,
        user_id=row.user_id,
        created_at=_req_dt(row.created_at),
        last_seen_at=_req_dt(row.last_seen_at),
        expires_at=_req_dt(row.expires_at),
        ip=row.ip,
        user_agent=row.user_agent,
    )


def _schedule(row: ScheduleRow) -> Schedule:
    value = _loads(row.value, "")
    return Schedule(
        id=_id(row.id),
        name=row.name,
        enabled=bool(row.enabled),
        control_id=row.control_id,
        value=value if isinstance(value, str | bool) else str(value),
        repeat="weekly" if row.repeat == "weekly" else "once",
        at_time=time.fromisoformat(row.at_time),
        on_date=date.fromisoformat(row.on_date) if row.on_date else None,
        days=frozenset(d for d in _loads(row.days, []) if isinstance(d, int) and 0 <= d <= 6),
        start_date=date.fromisoformat(row.start_date) if row.start_date else None,
        end_date=date.fromisoformat(row.end_date) if row.end_date else None,
        handled_until=_req_dt(row.handled_until),
        last_run_at=_dt(row.last_run_at),
        last_status=row.last_status,  # type: ignore[arg-type]
        last_message=row.last_message,
        created_by=row.created_by,
        created_at=_req_dt(row.created_at),
        updated_at=_req_dt(row.updated_at),
    )


def _schedule_values(fields: ScheduleFields) -> dict[str, Any]:
    if fields.repeat not in ("once", "weekly"):
        raise ValueError(f"unknown repeat {fields.repeat!r}")
    return {
        "name": fields.name,
        "enabled": fields.enabled,
        "control_id": fields.control_id,
        "value": _dumps(fields.value),
        "repeat": fields.repeat,
        "at_time": fields.at_time.strftime("%H:%M"),
        "on_date": fields.on_date.isoformat() if fields.on_date else None,
        "days": _dumps(sorted(fields.days)),
        "start_date": fields.start_date.isoformat() if fields.start_date else None,
        "end_date": fields.end_date.isoformat() if fields.end_date else None,
    }


def _panel_record(row: PanelRow) -> PanelRecord:
    return PanelRecord(
        id=_id(row.id),
        slug=row.slug,
        name=row.name,
        theme=Theme(row.theme),
        auth_mode=PanelAuthMode(row.auth_mode) if row.auth_mode else None,
        allowed_cidrs=tuple(_loads(row.allowed_cidrs, [])),
        settings=_loads(row.settings, {}),
        created_at=_req_dt(row.created_at),
        updated_at=_req_dt(row.updated_at),
    )


def _token(row: PanelTokenRow) -> PanelTokenRecord:
    return PanelTokenRecord(
        id=row.id,
        panel_id=row.panel_id,
        secret_hash=row.secret_hash,
        created_at=_req_dt(row.created_at),
        last_seen_at=_dt(row.last_seen_at),
        last_ip=row.last_ip,
        user_agent=row.user_agent,
        revoked_at=_dt(row.revoked_at),
    )


def _pairing(row: PairingCodeRow) -> PairingCodeRecord:
    return PairingCodeRecord(
        code_hash=row.code_hash,
        panel_id=row.panel_id,
        created_by=row.created_by,
        expires_at=_req_dt(row.expires_at),
        used_at=_dt(row.used_at),
    )


def _pin(row: PinRow) -> PinRecord:
    return PinRecord(
        id=_id(row.id),
        scope=row.scope,
        panel_id=row.panel_id,
        label=row.label,
        pin_hash=row.pin_hash,
        created_at=_req_dt(row.created_at),
        rotated_at=_dt(row.rotated_at),
    )


def _audit(row: AuditLogRow) -> AuditRecord:
    return AuditRecord(
        id=row.id,
        ts=_req_dt(row.ts),
        actor_type=ActorType(row.actor_type),
        actor_id=row.actor_id,
        action=row.action,
        target=row.target,
        detail=_loads(row.detail, {}),
        ip=row.ip,
    )


def _api_token(row: ApiTokenRow) -> ApiTokenRecord:
    return ApiTokenRecord(
        id=row.id,
        label=row.label,
        secret_hash=row.secret_hash,
        scopes=tuple(_loads(row.scopes, [])),
        created_by=row.created_by,
        created_at=_req_dt(row.created_at),
        last_used_at=_dt(row.last_used_at),
        revoked_at=_dt(row.revoked_at),
    )


def _binding(row: BindingRow) -> Binding:
    return Binding(
        device=row.device_id,
        address=row.address,
        role=BindingRole(row.role),
        min=row.min_value,
        max=row.max_value,
        params=_loads(row.params, {}),
    )


def _validate_setting(key: str, value: Any) -> None:
    if not key or len(key) > 64 or not all(c.isalnum() or c in "._-" for c in key):
        raise ValueError(f"invalid setting key {key!r}")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"setting {key!r} must be finite")
    if key not in DEFAULT_SETTINGS:
        return
    default = DEFAULT_SETTINGS[key]
    if isinstance(default, int) and (isinstance(value, bool) or not isinstance(value, int)):
        raise ValueError(f"setting {key!r} must be an integer")
    if isinstance(default, int) and value < 0:
        raise ValueError(f"setting {key!r} must not be negative")
    if key in SETTING_BOUNDS:
        low, high = SETTING_BOUNDS[key]
        if not low <= value <= high:
            raise ValueError(f"setting {key!r} must be between {low} and {high}")
    if key == "panel.auth_mode":
        PanelAuthMode(value)
    elif isinstance(default, str) and not isinstance(value, str):
        raise ValueError(f"setting {key!r} must be a string")


def _check_reassert(control: Control, known_devices: set[str] | frozenset[str]) -> None:
    unknown = [d for d in control.params.reassert_on if d not in known_devices]
    if unknown:
        raise ConflictError(
            f"control {control.id!r}: reassert_on refers to unknown device(s) {', '.join(map(repr, unknown))}"
        )


# --------------------------------------------------------------------------- repository
class Repo:
    """Synchronous data access for every table (see module docstring)."""

    def __init__(self, db: Database, *, clock: Clock | None = None) -> None:
        self.db = db
        self._clock = clock or SystemClock()

    def _now(self) -> datetime:
        return self._clock.now()

    def _now_iso(self) -> str:
        return utc_iso(self._clock.now())

    # ================================================================== site configuration
    def is_empty(self) -> bool:
        """True when no devices, controls or panels exist (first-run seed import trigger)."""
        with self.db.session() as s:
            for table in (DeviceRow, ControlRow, PanelRow):
                if s.exec(select(func.count()).select_from(table)).one() > 0:
                    return False
        return True

    def load_site(self) -> SiteConfig:
        """The whole site configuration, in insertion order (devices, controls) and id order (panels)."""
        with self.db.session() as s:
            device_rows = s.exec(select(DeviceRow).order_by(literal_column("devices.rowid"))).all()
            control_rows = s.exec(select(ControlRow).order_by(literal_column("controls.rowid"))).all()
            option_rows = s.exec(
                select(ControlOptionRow).order_by(col(ControlOptionRow.position), col(ControlOptionRow.id))
            ).all()
            binding_rows = s.exec(
                select(BindingRow).order_by(col(BindingRow.position), col(BindingRow.id))
            ).all()
            panel_rows = s.exec(select(PanelRow).order_by(col(PanelRow.id))).all()
            placement_rows = s.exec(
                select(PanelControlRow).order_by(col(PanelControlRow.section), col(PanelControlRow.position))
            ).all()
            devices = [self._device_from_row(r) for r in device_rows]
            controls = self._controls_from_rows(control_rows, option_rows, binding_rows)
            panels = self._panels_from_rows(panel_rows, placement_rows)
        return SiteConfig(devices=tuple(devices), controls=tuple(controls), panels=tuple(panels))

    def replace_site(self, site: SiteConfig) -> None:
        """Make the DB's site configuration equal to ``site`` in one transaction.

        Rows are updated in place by identity; rows absent from ``site`` are deleted (cascading to
        their options, bindings, placements, control memory, and — for removed panels — tokens, PIN
        overrides and pairing codes). Users, sessions, settings and the audit log are untouched.
        """
        keep_devices = {d.id for d in site.devices}
        keep_controls = {c.id for c in site.controls}
        keep_panels = {p.slug for p in site.panels}
        for control in site.controls:
            _check_reassert(control, keep_devices)
        try:
            with self.db.session() as s:
                for device in site.devices:
                    self._upsert_device(s, device)
                s.exec(delete(ControlRow).where(col(ControlRow.id).not_in(keep_controls)))
                for control in site.controls:
                    self._upsert_control(s, control)
                s.exec(delete(DeviceRow).where(col(DeviceRow.id).not_in(keep_devices)))
                s.exec(delete(PanelRow).where(col(PanelRow.slug).not_in(keep_panels)))
                for panel in site.panels:
                    self._upsert_panel(s, panel)
        except IntegrityError as exc:
            raise ConflictError(f"site replace refused by a constraint: {exc.orig}") from exc

    # ------------------------------------------------------------------ devices
    def list_devices(self) -> list[Device]:
        with self.db.session() as s:
            rows = s.exec(select(DeviceRow).order_by(literal_column("devices.rowid"))).all()
            return [self._device_from_row(r) for r in rows]

    def get_device(self, device_id: str) -> Device | None:
        with self.db.session() as s:
            row = s.get(DeviceRow, device_id)
            return None if row is None else self._device_from_row(row)

    def upsert_device(self, device: Device) -> None:
        with self.db.session() as s:
            self._upsert_device(s, device)

    def set_device_enabled(self, device_id: str, enabled: bool) -> bool:
        with self.db.session() as s:
            result = s.exec(
                update(DeviceRow)
                .where(col(DeviceRow.id) == device_id)
                .values(enabled=enabled, updated_at=self._now_iso())
            )
            return result.rowcount > 0

    def delete_device(self, device_id: str) -> bool:
        """Delete a device.

        Raises :class:`ConflictError` while anything still refers to it: bindings (a foreign key), a
        control's ``params.reassert_on`` or another device's ``config.health_from`` (JSON, so checked
        here — otherwise the next load would carry a dangling reference).
        """
        try:
            with self.db.session() as s:
                users: list[str] = []
                for row in s.exec(select(ControlRow)).all():
                    params = _loads(row.params, {})
                    if device_id in (params.get("reassert_on") or ()):
                        users.append(f"control {row.id!r} (reassert_on)")
                for row in s.exec(select(DeviceRow).where(col(DeviceRow.id) != device_id)).all():
                    if _loads(row.config, {}).get("health_from") == device_id:
                        users.append(f"device {row.id!r} (health_from)")
                if users:
                    raise ConflictError(f"device {device_id!r} is still referenced by {', '.join(users)}")
                result = s.exec(delete(DeviceRow).where(col(DeviceRow.id) == device_id))
                return result.rowcount > 0
        except IntegrityError as exc:
            raise ConflictError(f"device {device_id!r} is still used by bindings") from exc

    def _device_from_row(self, row: DeviceRow) -> Device:
        return Device(
            id=row.id,
            name=row.name,
            driver=row.driver,
            enabled=bool(row.enabled),
            group=row.group_label,
            config=_loads(row.config, {}),
            secret=row.secret_ref,
        )

    def _upsert_device(self, s: Session, device: Device) -> None:
        now = self._now_iso()
        row = s.get(DeviceRow, device.id)
        if row is None:
            row = DeviceRow(
                id=device.id, name=device.name, driver=device.driver, created_at=now, updated_at=now
            )
        row.name = device.name
        row.driver = device.driver
        row.enabled = device.enabled
        row.group_label = device.group
        row.config = _dumps(device.config)
        row.secret_ref = device.secret
        row.updated_at = now
        s.add(row)
        s.flush()

    # ------------------------------------------------------------------ controls
    def list_controls(self) -> list[Control]:
        with self.db.session() as s:
            control_rows = s.exec(select(ControlRow).order_by(literal_column("controls.rowid"))).all()
            option_rows = s.exec(
                select(ControlOptionRow).order_by(col(ControlOptionRow.position), col(ControlOptionRow.id))
            ).all()
            binding_rows = s.exec(
                select(BindingRow).order_by(col(BindingRow.position), col(BindingRow.id))
            ).all()
            return self._controls_from_rows(control_rows, option_rows, binding_rows)

    def get_control(self, control_id: str) -> Control | None:
        with self.db.session() as s:
            row = s.get(ControlRow, control_id)
            if row is None:
                return None
            options = s.exec(
                select(ControlOptionRow)
                .where(col(ControlOptionRow.control_id) == control_id)
                .order_by(col(ControlOptionRow.position), col(ControlOptionRow.id))
            ).all()
            bindings = s.exec(
                select(BindingRow)
                .where(col(BindingRow.control_id) == control_id)
                .order_by(col(BindingRow.position), col(BindingRow.id))
            ).all()
            return self._controls_from_rows([row], options, bindings)[0]

    def upsert_control(self, control: Control) -> None:
        """Create or update a control, replacing its options and bindings.

        Raises :class:`ConflictError` when a binding or ``params.reassert_on`` names an unknown device.
        """
        try:
            with self.db.session() as s:
                if control.params.reassert_on:
                    known = set(
                        s.exec(
                            select(DeviceRow.id).where(col(DeviceRow.id).in_(control.params.reassert_on))
                        ).all()
                    )
                    _check_reassert(control, known)
                self._upsert_control(s, control)
        except IntegrityError as exc:
            raise ConflictError(f"control {control.id!r} refused by a constraint: {exc.orig}") from exc

    def delete_control(self, control_id: str) -> bool:
        """Delete a control (cascades to options, bindings, placements and control memory)."""
        with self.db.session() as s:
            return s.exec(delete(ControlRow).where(col(ControlRow.id) == control_id)).rowcount > 0

    def _controls_from_rows(
        self,
        control_rows: Sequence[ControlRow],
        option_rows: Sequence[ControlOptionRow],
        binding_rows: Sequence[BindingRow],
    ) -> list[Control]:
        options_by_control: dict[str, list[ControlOptionRow]] = {}
        for opt in option_rows:
            options_by_control.setdefault(opt.control_id, []).append(opt)
        control_bindings: dict[str, list[Binding]] = {}
        option_bindings: dict[int, list[Binding]] = {}
        for b in binding_rows:
            if b.option_id is None:
                control_bindings.setdefault(b.control_id, []).append(_binding(b))
            else:
                option_bindings.setdefault(b.option_id, []).append(_binding(b))
        controls: list[Control] = []
        for row in control_rows:
            options = tuple(
                Option(
                    key=o.key,
                    label=o.label,
                    icon=o.icon,
                    confirm=ConfirmMode(o.confirm),
                    bindings=tuple(option_bindings.get(o.id or -1, ())),
                )
                for o in options_by_control.get(row.id, ())
            )
            controls.append(
                Control(
                    id=row.id,
                    kind=ControlKind(row.kind),
                    label=row.label,
                    icon=row.icon,
                    params=ControlParams.model_validate(_loads(row.params, {})),
                    options=options,
                    bindings=tuple(control_bindings.get(row.id, ())),
                )
            )
        return controls

    def _upsert_control(self, s: Session, control: Control) -> None:
        now = self._now_iso()
        row = s.get(ControlRow, control.id)
        if row is None:
            row = ControlRow(
                id=control.id, kind=control.kind.value, label=control.label, created_at=now, updated_at=now
            )
        row.kind = control.kind.value
        row.label = control.label
        row.icon = control.icon
        row.params = _dumps(control.params.model_dump(mode="json", exclude_defaults=True))
        row.updated_at = now
        s.add(row)
        s.exec(delete(BindingRow).where(col(BindingRow.control_id) == control.id))
        s.exec(delete(ControlOptionRow).where(col(ControlOptionRow.control_id) == control.id))
        s.flush()
        for position, binding in enumerate(control.bindings):
            s.add(self._binding_row(control.id, None, position, binding))
        for opt_position, option in enumerate(control.options):
            opt_row = ControlOptionRow(
                control_id=control.id,
                key=option.key,
                label=option.label,
                icon=option.icon,
                confirm=option.confirm.value,
                position=opt_position,
            )
            s.add(opt_row)
            s.flush()
            for position, binding in enumerate(option.bindings):
                s.add(self._binding_row(control.id, opt_row.id, position, binding))
        s.flush()

    @staticmethod
    def _binding_row(control_id: str, option_id: int | None, position: int, b: Binding) -> BindingRow:
        return BindingRow(
            control_id=control_id,
            option_id=option_id,
            device_id=b.device,
            address=b.address,
            role=b.role.value,
            min_value=b.min,
            max_value=b.max,
            params=_dumps(b.params),
            position=position,
        )

    # ------------------------------------------------------------------ panels
    def list_panels(self) -> list[Panel]:
        with self.db.session() as s:
            panel_rows = s.exec(select(PanelRow).order_by(col(PanelRow.id))).all()
            placement_rows = s.exec(
                select(PanelControlRow).order_by(col(PanelControlRow.section), col(PanelControlRow.position))
            ).all()
            return self._panels_from_rows(panel_rows, placement_rows)

    def get_panel(self, slug: str) -> Panel | None:
        with self.db.session() as s:
            row = s.exec(select(PanelRow).where(col(PanelRow.slug) == slug)).first()
            if row is None:
                return None
            placements = s.exec(
                select(PanelControlRow)
                .where(col(PanelControlRow.panel_id) == row.id)
                .order_by(col(PanelControlRow.section), col(PanelControlRow.position))
            ).all()
            return self._panels_from_rows([row], placements)[0]

    def list_panel_records(self) -> list[PanelRecord]:
        with self.db.session() as s:
            return [_panel_record(r) for r in s.exec(select(PanelRow).order_by(col(PanelRow.id))).all()]

    def get_panel_record(self, slug: str) -> PanelRecord | None:
        with self.db.session() as s:
            row = s.exec(select(PanelRow).where(col(PanelRow.slug) == slug)).first()
            return None if row is None else _panel_record(row)

    def get_panel_record_by_id(self, panel_id: int) -> PanelRecord | None:
        with self.db.session() as s:
            row = s.get(PanelRow, panel_id)
            return None if row is None else _panel_record(row)

    def upsert_panel(self, panel: Panel) -> int:
        """Create or update a panel by slug, replacing its placements; returns the panel id.

        Raises :class:`ConflictError` when a placement names an unknown control.
        """
        try:
            with self.db.session() as s:
                return self._upsert_panel(s, panel)
        except IntegrityError as exc:
            raise ConflictError(f"panel {panel.slug!r} refused by a constraint: {exc.orig}") from exc

    def set_panel_theme(self, slug: str, theme: Theme) -> bool:
        with self.db.session() as s:
            result = s.exec(
                update(PanelRow)
                .where(col(PanelRow.slug) == slug)
                .values(theme=Theme(theme).value, updated_at=self._now_iso())
            )
            return result.rowcount > 0

    def delete_panel(self, slug: str) -> bool:
        """Delete a panel (cascades to placements, tokens, PIN overrides and pairing codes)."""
        with self.db.session() as s:
            return s.exec(delete(PanelRow).where(col(PanelRow.slug) == slug)).rowcount > 0

    def _panels_from_rows(
        self, panel_rows: Sequence[PanelRow], placement_rows: Sequence[PanelControlRow]
    ) -> list[Panel]:
        by_panel: dict[int, list[Placement]] = {}
        for p in placement_rows:
            by_panel.setdefault(p.panel_id, []).append(
                Placement(
                    control=p.control_id,
                    section=Section(p.section),
                    position=p.position,
                    max_level=p.max_level,
                    mute=p.mute_control_id,
                    label_override=p.label_override,
                    options=_placement_options(p.options, f"panel #{p.panel_id} {p.section}:{p.control_id}"),
                )
            )
        panels: list[Panel] = []
        for row in panel_rows:
            placements = sorted(
                by_panel.get(row.id or -1, ()),
                key=lambda p: (0 if p.section is Section.MAIN else 1, p.position),
            )
            panels.append(
                Panel(
                    slug=row.slug,
                    name=row.name,
                    theme=Theme(row.theme),
                    auth_mode=PanelAuthMode(row.auth_mode) if row.auth_mode else None,
                    allowed_cidrs=tuple(_loads(row.allowed_cidrs, [])),
                    settings=_loads(row.settings, {}),
                    placements=tuple(placements),
                )
            )
        return panels

    def _upsert_panel(self, s: Session, panel: Panel) -> int:
        now = self._now_iso()
        row = s.exec(select(PanelRow).where(col(PanelRow.slug) == panel.slug)).first()
        if row is None:
            row = PanelRow(slug=panel.slug, name=panel.name, created_at=now, updated_at=now)
        row.name = panel.name
        row.theme = panel.theme.value
        row.auth_mode = panel.auth_mode.value if panel.auth_mode else None
        row.allowed_cidrs = _dumps(list(panel.allowed_cidrs))
        row.settings = _dumps(panel.settings)
        row.updated_at = now
        s.add(row)
        s.flush()
        panel_id = _id(row.id)
        s.exec(delete(PanelControlRow).where(col(PanelControlRow.panel_id) == panel_id))
        for p in panel.placements:
            s.add(
                PanelControlRow(
                    panel_id=panel_id,
                    control_id=p.control,
                    section=p.section.value,
                    position=p.position,
                    max_level=p.max_level,
                    mute_control_id=p.mute,
                    label_override=p.label_override,
                    options=None if p.options is None else json.dumps(list(p.options)),
                )
            )
        s.flush()
        return panel_id

    # ================================================================== users
    def create_user(
        self, username: str, *, role: str, pw_hash: str, display_name: str | None = None, active: bool = True
    ) -> UserRecord:
        """Create a user. Usernames are unique case-insensitively (:class:`ConflictError`)."""
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}")
        if not username or len(username) > 64:
            raise ValueError("username must be 1-64 characters")
        now = self._now_iso()
        row = UserRow(
            username=username,
            display_name=display_name,
            role=role,
            pw_hash=pw_hash,
            active=active,
            consecutive_failures=0,
            created_at=now,
            updated_at=now,
            password_changed_at=now,
        )
        try:
            with self.db.session() as s:
                s.add(row)
                s.flush()
                return _user(row)
        except IntegrityError as exc:
            raise ConflictError(f"username {username!r} already exists") from exc

    def get_user(self, user_id: int) -> UserRecord | None:
        with self.db.session() as s:
            row = s.get(UserRow, user_id)
            return None if row is None else _user(row)

    def get_user_by_username(self, username: str) -> UserRecord | None:
        """Case-insensitive lookup (the column is ``COLLATE NOCASE``)."""
        with self.db.session() as s:
            row = s.exec(select(UserRow).where(col(UserRow.username) == username)).first()
            return None if row is None else _user(row)

    def list_users(self) -> list[UserRecord]:
        with self.db.session() as s:
            return [_user(r) for r in s.exec(select(UserRow).order_by(col(UserRow.username))).all()]

    def count_users(self) -> int:
        with self.db.session() as s:
            return int(s.exec(select(func.count()).select_from(UserRow)).one())

    def update_user(
        self,
        user_id: int,
        *,
        display_name: str | _Unset | None = UNSET,
        role: str | _Unset = UNSET,
        active: bool | _Unset = UNSET,
    ) -> UserRecord | None:
        values: dict[str, Any] = {}
        if not isinstance(display_name, _Unset):
            values["display_name"] = display_name
        if not isinstance(role, _Unset):
            if role not in ROLES:
                raise ValueError(f"unknown role {role!r}")
            values["role"] = role
        if not isinstance(active, _Unset):
            values["active"] = active
            if active:
                values["consecutive_failures"] = 0
        with self.db.session() as s:
            row = s.get(UserRow, user_id)
            if row is None:
                return None
            for name, value in values.items():
                setattr(row, name, value)
            row.updated_at = self._now_iso()
            s.add(row)
            s.flush()
            return _user(row)

    def set_password_hash(self, user_id: int, pw_hash: str, *, changed: bool = True) -> bool:
        """Store a new hash. ``changed=False`` is a transparent re-hash (profile upgrade), which does
        not move ``password_changed_at``."""
        now = self._now_iso()
        values: dict[str, Any] = {"pw_hash": pw_hash, "updated_at": now}
        if changed:
            values["password_changed_at"] = now
        with self.db.session() as s:
            return s.exec(update(UserRow).where(col(UserRow.id) == user_id).values(**values)).rowcount > 0

    def record_login_success(self, user_id: int) -> None:
        now = self._now_iso()
        with self.db.session() as s:
            s.exec(
                update(UserRow)
                .where(col(UserRow.id) == user_id)
                .values(consecutive_failures=0, last_login_at=now, updated_at=now)
            )

    def record_login_failure(self, user_id: int, *, disable_after: int | None = None) -> int:
        """Count a failed login; disable the account at ``disable_after``. Returns the new count.

        One atomic ``UPDATE ... RETURNING``, so concurrent failures (a brute-force burst) are never
        lost or under-counted.
        """
        failures = col(UserRow.consecutive_failures)
        values: dict[str, Any] = {"consecutive_failures": failures + 1, "updated_at": self._now_iso()}
        if disable_after is not None:
            values["active"] = case((failures + 1 >= disable_after, False), else_=col(UserRow.active))
        with self.db.session() as s:
            count = s.exec(
                update(UserRow).where(col(UserRow.id) == user_id).values(**values).returning(failures)
            ).first()
            if count is None:
                raise NotFoundError(f"user {user_id} not found")
            return int(count[0])

    def unlock_user(self, user_id: int) -> bool:
        """Re-enable a user and clear the failure counter (``automation-server user unlock``)."""
        with self.db.session() as s:
            result = s.exec(
                update(UserRow)
                .where(col(UserRow.id) == user_id)
                .values(active=True, consecutive_failures=0, updated_at=self._now_iso())
            )
            return result.rowcount > 0

    def delete_user(self, user_id: int) -> bool:
        """Delete a user (cascades to sessions; pairing codes/API tokens keep a NULL creator)."""
        with self.db.session() as s:
            return s.exec(delete(UserRow).where(col(UserRow.id) == user_id)).rowcount > 0

    # ================================================================== sessions
    def create_session(
        self,
        *,
        sid_hash: str,
        user_id: int,
        expires_at: datetime,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> SessionRecord:
        now = self._now_iso()
        row = SessionRow(
            sid_hash=sid_hash,
            user_id=user_id,
            created_at=now,
            last_seen_at=now,
            expires_at=utc_iso(expires_at),
            ip=ip,
            user_agent=(user_agent or "")[:512] or None,
        )
        try:
            with self.db.session() as s:
                s.add(row)
                s.flush()
                return _session(row)
        except IntegrityError as exc:
            raise ConflictError("session could not be created") from exc

    def get_session(self, sid_hash: str) -> SessionRecord | None:
        with self.db.session() as s:
            row = s.get(SessionRow, sid_hash)
            return None if row is None else _session(row)

    def list_sessions(self, user_id: int | None = None) -> list[SessionRecord]:
        stmt = select(SessionRow).order_by(col(SessionRow.created_at).desc())
        if user_id is not None:
            stmt = stmt.where(col(SessionRow.user_id) == user_id)
        with self.db.session() as s:
            return [_session(r) for r in s.exec(stmt).all()]

    def touch_session(self, sid_hash: str, *, at: datetime | None = None) -> bool:
        with self.db.session() as s:
            result = s.exec(
                update(SessionRow)
                .where(col(SessionRow.sid_hash) == sid_hash)
                .values(last_seen_at=utc_iso(at or self._now()))
            )
            return result.rowcount > 0

    def delete_session(self, sid_hash: str) -> bool:
        with self.db.session() as s:
            return s.exec(delete(SessionRow).where(col(SessionRow.sid_hash) == sid_hash)).rowcount > 0

    def delete_user_sessions(self, user_id: int, *, except_sid_hash: str | None = None) -> int:
        stmt = delete(SessionRow).where(col(SessionRow.user_id) == user_id)
        if except_sid_hash is not None:
            stmt = stmt.where(col(SessionRow.sid_hash) != except_sid_hash)
        with self.db.session() as s:
            return s.exec(stmt).rowcount

    def delete_expired_sessions(self, *, idle: timedelta | None = None, now: datetime | None = None) -> int:
        """Delete sessions past ``expires_at`` or (when ``idle`` is given) idle for longer than ``idle``."""
        now = now or self._now()
        conditions = [col(SessionRow.expires_at) <= utc_iso(now)]
        if idle is not None:
            conditions.append(col(SessionRow.last_seen_at) <= utc_iso(now - idle))
        with self.db.session() as s:
            return s.exec(delete(SessionRow).where(or_(*conditions))).rowcount

    # ================================================================== panel tokens
    def create_panel_token(
        self,
        *,
        token_id: str,
        panel_id: int,
        secret_hash: str,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> PanelTokenRecord:
        now = self._now_iso()
        row = PanelTokenRow(
            id=token_id,
            panel_id=panel_id,
            secret_hash=secret_hash,
            created_at=now,
            last_seen_at=now,
            last_ip=ip,
            user_agent=(user_agent or "")[:512] or None,
        )
        try:
            with self.db.session() as s:
                s.add(row)
                s.flush()
                return _token(row)
        except IntegrityError as exc:
            raise ConflictError("panel token could not be created (unknown panel or duplicate id)") from exc

    def get_panel_token(self, token_id: str) -> PanelTokenRecord | None:
        with self.db.session() as s:
            row = s.get(PanelTokenRow, token_id)
            return None if row is None else _token(row)

    def list_panel_tokens(
        self, panel_id: int | None = None, *, include_revoked: bool = False
    ) -> list[PanelTokenRecord]:
        stmt = select(PanelTokenRow).order_by(col(PanelTokenRow.created_at))
        if panel_id is not None:
            stmt = stmt.where(col(PanelTokenRow.panel_id) == panel_id)
        if not include_revoked:
            stmt = stmt.where(col(PanelTokenRow.revoked_at).is_(None))
        with self.db.session() as s:
            return [_token(r) for r in s.exec(stmt).all()]

    def touch_panel_token(
        self, token_id: str, *, ip: str | None = None, user_agent: str | None = None
    ) -> bool:
        values: dict[str, Any] = {"last_seen_at": self._now_iso()}
        if ip is not None:
            values["last_ip"] = ip
        if user_agent is not None:
            values["user_agent"] = user_agent[:512]
        with self.db.session() as s:
            result = s.exec(update(PanelTokenRow).where(col(PanelTokenRow.id) == token_id).values(**values))
            return result.rowcount > 0

    def revoke_panel_token(self, token_id: str) -> bool:
        """Revoke one token; returns False when unknown or already revoked."""
        with self.db.session() as s:
            result = s.exec(
                update(PanelTokenRow)
                .where(col(PanelTokenRow.id) == token_id, col(PanelTokenRow.revoked_at).is_(None))
                .values(revoked_at=self._now_iso())
            )
            return result.rowcount > 0

    def revoke_panel_tokens(self, panel_id: int) -> list[str]:
        """Revoke every live token of a panel; returns the revoked token ids (to close their sockets)."""
        with self.db.session() as s:
            ids = list(
                s.exec(
                    select(PanelTokenRow.id).where(
                        col(PanelTokenRow.panel_id) == panel_id, col(PanelTokenRow.revoked_at).is_(None)
                    )
                ).all()
            )
            if ids:
                s.exec(
                    update(PanelTokenRow)
                    .where(col(PanelTokenRow.id).in_(ids))
                    .values(revoked_at=self._now_iso())
                )
            return ids

    def delete_panel_token(self, token_id: str) -> bool:
        with self.db.session() as s:
            return s.exec(delete(PanelTokenRow).where(col(PanelTokenRow.id) == token_id)).rowcount > 0

    # ================================================================== pairing codes
    def create_pairing_code(
        self, *, code_hash: str, panel_id: int, expires_at: datetime, created_by: int | None = None
    ) -> PairingCodeRecord:
        row = PairingCodeRow(
            code_hash=code_hash, panel_id=panel_id, created_by=created_by, expires_at=utc_iso(expires_at)
        )
        try:
            with self.db.session() as s:
                s.add(row)
                s.flush()
                return _pairing(row)
        except IntegrityError as exc:
            raise ConflictError(
                "pairing code could not be created (unknown panel or duplicate code)"
            ) from exc

    def get_pairing_code(self, code_hash: str) -> PairingCodeRecord | None:
        with self.db.session() as s:
            row = s.get(PairingCodeRow, code_hash)
            return None if row is None else _pairing(row)

    def list_pairing_codes(
        self, *, panel_id: int | None = None, outstanding_only: bool = True
    ) -> list[PairingCodeRecord]:
        stmt = select(PairingCodeRow).order_by(col(PairingCodeRow.expires_at))
        if panel_id is not None:
            stmt = stmt.where(col(PairingCodeRow.panel_id) == panel_id)
        if outstanding_only:
            stmt = stmt.where(
                col(PairingCodeRow.used_at).is_(None), col(PairingCodeRow.expires_at) > self._now_iso()
            )
        with self.db.session() as s:
            return [_pairing(r) for r in s.exec(stmt).all()]

    def use_pairing_code(self, code_hash: str) -> PairingCodeRecord | None:
        """Atomically consume an outstanding, unexpired code. Returns it, or None (single use)."""
        now = self._now_iso()
        with self.db.session() as s:
            result = s.exec(
                update(PairingCodeRow)
                .where(
                    col(PairingCodeRow.code_hash) == code_hash,
                    col(PairingCodeRow.used_at).is_(None),
                    col(PairingCodeRow.expires_at) > now,
                )
                .values(used_at=now)
            )
            if result.rowcount == 0:
                return None
            row = s.get(PairingCodeRow, code_hash)
            return None if row is None else _pairing(row)

    def burn_pairing_codes(self, panel_id: int | None = None) -> int:
        """Invalidate every outstanding code (optionally of one panel); returns how many were burned."""
        now = self._now_iso()
        stmt = update(PairingCodeRow).where(col(PairingCodeRow.used_at).is_(None)).values(used_at=now)
        if panel_id is not None:
            stmt = stmt.where(col(PairingCodeRow.panel_id) == panel_id)
        with self.db.session() as s:
            return s.exec(stmt).rowcount

    def delete_expired_pairing_codes(self, *, now: datetime | None = None) -> int:
        """Delete codes that are expired or used."""
        stamp = utc_iso(now or self._now())
        with self.db.session() as s:
            return s.exec(
                delete(PairingCodeRow).where(
                    or_(col(PairingCodeRow.expires_at) <= stamp, col(PairingCodeRow.used_at).is_not(None))
                )
            ).rowcount

    # ================================================================== PINs
    def set_pin(self, *, pin_hash: str, panel_id: int | None = None, label: str = "default") -> PinRecord:
        """Set the site PIN (``panel_id=None``) or a panel override; rotates an existing one in place."""
        scope = "site" if panel_id is None else "panel"
        now = self._now_iso()
        try:
            with self.db.session() as s:
                stmt = select(PinRow).where(col(PinRow.scope) == scope, col(PinRow.label) == label)
                stmt = stmt.where(
                    col(PinRow.panel_id).is_(None) if panel_id is None else col(PinRow.panel_id) == panel_id
                )
                row = s.exec(stmt).first()
                if row is None:
                    row = PinRow(
                        scope=scope, panel_id=panel_id, label=label, pin_hash=pin_hash, created_at=now
                    )
                else:
                    row.pin_hash = pin_hash
                    row.rotated_at = now
                s.add(row)
                s.flush()
                return _pin(row)
        except IntegrityError as exc:
            raise ConflictError(f"PIN for panel {panel_id} could not be stored") from exc

    def get_site_pin(self, label: str = "default") -> PinRecord | None:
        with self.db.session() as s:
            row = s.exec(
                select(PinRow).where(col(PinRow.scope) == "site", col(PinRow.label) == label)
            ).first()
            return None if row is None else _pin(row)

    def get_panel_pin(self, panel_id: int, label: str = "default") -> PinRecord | None:
        with self.db.session() as s:
            row = s.exec(
                select(PinRow).where(
                    col(PinRow.scope) == "panel", col(PinRow.panel_id) == panel_id, col(PinRow.label) == label
                )
            ).first()
            return None if row is None else _pin(row)

    def list_pins(self) -> list[PinRecord]:
        with self.db.session() as s:
            return [_pin(r) for r in s.exec(select(PinRow).order_by(col(PinRow.id))).all()]

    def delete_pin(self, pin_id: int) -> bool:
        with self.db.session() as s:
            return s.exec(delete(PinRow).where(col(PinRow.id) == pin_id)).rowcount > 0

    # ================================================================== settings
    def get_setting(self, key: str, default: Any = UNSET) -> Any:
        """A setting's value: the stored row, else :data:`DEFAULT_SETTINGS`, else ``default``.

        Raises ``KeyError`` when none of those exist.
        """
        with self.db.session() as s:
            row = s.get(SettingRow, key)
            if row is not None:
                return _loads(row.value)
        if key in DEFAULT_SETTINGS:
            return DEFAULT_SETTINGS[key]
        if isinstance(default, _Unset):
            raise KeyError(key)
        return default

    def get_settings(self) -> dict[str, Any]:
        """Defaults overlaid with every stored setting."""
        merged = dict(DEFAULT_SETTINGS)
        with self.db.session() as s:
            for row in s.exec(select(SettingRow)).all():
                merged[row.key] = _loads(row.value)
        return merged

    def set_setting(self, key: str, value: Any, *, updated_by: int | None = None) -> None:
        self.set_settings({key: value}, updated_by=updated_by)

    def set_settings(self, values: Mapping[str, Any], *, updated_by: int | None = None) -> None:
        """Store several settings in one transaction (validated against the defaults' types and
        :data:`SETTING_BOUNDS`; ``elevation.idle_s`` may not exceed ``elevation.absolute_s``).

        Whoever saves settings must also apply them to the live services
        (``Services.auth.apply_settings(repo.get_settings())``); see ``services.AuthServices``.
        """
        for key, value in values.items():
            _validate_setting(key, value)
        now = self._now_iso()
        with self.db.session() as s:
            if {"elevation.idle_s", "elevation.absolute_s"} & set(values):
                merged = dict(DEFAULT_SETTINGS)
                for row in s.exec(select(SettingRow)).all():
                    merged[row.key] = _loads(row.value)
                merged.update(values)
                if int(merged["elevation.idle_s"]) > int(merged["elevation.absolute_s"]):
                    raise ValueError("elevation.idle_s must not exceed elevation.absolute_s")
            for key, value in values.items():
                row = s.get(SettingRow, key) or SettingRow(key=key, value="null", updated_at=now)
                row.value = _dumps(value)
                row.updated_at = now
                row.updated_by = updated_by
                s.add(row)

    def delete_setting(self, key: str) -> bool:
        """Remove a stored setting (it falls back to its default)."""
        with self.db.session() as s:
            return s.exec(delete(SettingRow).where(col(SettingRow.key) == key)).rowcount > 0

    # ================================================================== control memory
    def get_control_memory(self, control_id: str) -> Any | None:
        with self.db.session() as s:
            row = s.get(ControlMemoryRow, control_id)
            return None if row is None else _loads(row.value)

    def load_control_memory(self) -> dict[str, Any]:
        with self.db.session() as s:
            return {r.control_id: _loads(r.value) for r in s.exec(select(ControlMemoryRow)).all()}

    def set_control_memory(self, control_id: str, value: Any) -> None:
        """Remember the last commanded value of a ``reassert_on`` control (JSON-serializable)."""
        now = self._now_iso()
        try:
            with self.db.session() as s:
                row = s.get(ControlMemoryRow, control_id) or ControlMemoryRow(
                    control_id=control_id, value="null", updated_at=now
                )
                row.value = _dumps(value)
                row.updated_at = now
                s.add(row)
        except IntegrityError as exc:
            raise NotFoundError(f"control {control_id!r} not found") from exc

    def delete_control_memory(self, control_id: str) -> bool:
        with self.db.session() as s:
            return (
                s.exec(
                    delete(ControlMemoryRow).where(col(ControlMemoryRow.control_id) == control_id)
                ).rowcount
                > 0
            )

    # ================================================================== audit log
    def insert_audit(self, records: Iterable[AuditRecord]) -> int:
        """Batch-insert audit rows in one transaction; returns how many were written."""
        rows = [
            AuditLogRow(
                ts=utc_iso(r.ts),
                actor_type=ActorType(r.actor_type).value,
                actor_id=r.actor_id,
                action=r.action,
                target=r.target,
                detail=_dumps(dict(r.detail)),
                ip=r.ip,
            )
            for r in records
        ]
        if not rows:
            return 0
        with self.db.session() as s:
            s.add_all(rows)
        return len(rows)

    def query_audit(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        actor_type: ActorType | str | None = None,
        actor_id: str | None = None,
        action: str | Sequence[str] | None = None,
        target: str | None = None,
        search: str | None = None,
        before_id: int | None = None,
        limit: int = 100,
    ) -> list[AuditRecord]:
        """Newest-first audit rows matching every given filter.

        ``action`` accepts one name, a list of names, or a prefix ending in ``*`` (``"login_*"``).
        ``search`` is a case-insensitive substring match over action, target, actor id and detail.
        Paginate with ``before_id`` = the smallest id of the previous page.
        """
        limit = max(1, min(int(limit), 1000))
        stmt = select(AuditLogRow).order_by(col(AuditLogRow.id).desc()).limit(limit)
        if since is not None:
            stmt = stmt.where(col(AuditLogRow.ts) >= utc_iso(since))
        if until is not None:
            stmt = stmt.where(col(AuditLogRow.ts) < utc_iso(until))
        if actor_type is not None:
            stmt = stmt.where(col(AuditLogRow.actor_type) == ActorType(actor_type).value)
        if actor_id is not None:
            stmt = stmt.where(col(AuditLogRow.actor_id) == actor_id)
        if isinstance(action, str):
            if action.endswith("*"):
                stmt = stmt.where(col(AuditLogRow.action).startswith(action[:-1], autoescape=True))
            else:
                stmt = stmt.where(col(AuditLogRow.action) == action)
        elif action is not None:
            stmt = stmt.where(col(AuditLogRow.action).in_(list(action)))
        if target is not None:
            stmt = stmt.where(col(AuditLogRow.target) == target)
        if search:
            escaped = search.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            needle = f"%{escaped}%"
            stmt = stmt.where(
                or_(
                    func.lower(col(AuditLogRow.action)).like(needle, escape="\\"),
                    func.lower(col(AuditLogRow.target)).like(needle, escape="\\"),
                    func.lower(col(AuditLogRow.actor_id)).like(needle, escape="\\"),
                    func.lower(col(AuditLogRow.detail)).like(needle, escape="\\"),
                )
            )
        if before_id is not None:
            stmt = stmt.where(col(AuditLogRow.id) < before_id)
        with self.db.session() as s:
            return [_audit(r) for r in s.exec(stmt).all()]

    def prune_audit(self, *, older_than: datetime) -> int:
        """Delete audit rows strictly older than ``older_than``; returns the count."""
        with self.db.session() as s:
            return s.exec(delete(AuditLogRow).where(col(AuditLogRow.ts) < utc_iso(older_than))).rowcount

    # ================================================================== API tokens (v1.1)
    def create_api_token(
        self,
        *,
        token_id: str,
        label: str,
        secret_hash: str,
        scopes: Sequence[str] = (),
        created_by: int | None = None,
    ) -> ApiTokenRecord:
        row = ApiTokenRow(
            id=token_id,
            label=label,
            secret_hash=secret_hash,
            scopes=_dumps(list(scopes)),
            created_by=created_by,
            created_at=self._now_iso(),
        )
        try:
            with self.db.session() as s:
                s.add(row)
                s.flush()
                return _api_token(row)
        except IntegrityError as exc:
            raise ConflictError(f"API token {token_id!r} already exists") from exc

    def get_api_token(self, token_id: str) -> ApiTokenRecord | None:
        with self.db.session() as s:
            row = s.get(ApiTokenRow, token_id)
            return None if row is None else _api_token(row)

    def list_api_tokens(self, *, include_revoked: bool = False) -> list[ApiTokenRecord]:
        stmt = select(ApiTokenRow).order_by(col(ApiTokenRow.created_at))
        if not include_revoked:
            stmt = stmt.where(col(ApiTokenRow.revoked_at).is_(None))
        with self.db.session() as s:
            return [_api_token(r) for r in s.exec(stmt).all()]

    def touch_api_token(self, token_id: str) -> bool:
        with self.db.session() as s:
            result = s.exec(
                update(ApiTokenRow)
                .where(col(ApiTokenRow.id) == token_id)
                .values(last_used_at=self._now_iso())
            )
            return result.rowcount > 0

    def revoke_api_token(self, token_id: str) -> bool:
        with self.db.session() as s:
            result = s.exec(
                update(ApiTokenRow)
                .where(col(ApiTokenRow.id) == token_id, col(ApiTokenRow.revoked_at).is_(None))
                .values(revoked_at=self._now_iso())
            )
            return result.rowcount > 0

    def delete_api_token(self, token_id: str) -> bool:
        with self.db.session() as s:
            return s.exec(delete(ApiTokenRow).where(col(ApiTokenRow.id) == token_id)).rowcount > 0

    # ================================================================== schedules
    def list_schedules(self) -> list[Schedule]:
        with self.db.session() as s:
            rows = s.exec(select(ScheduleRow).order_by(col(ScheduleRow.at_time), col(ScheduleRow.id))).all()
            return [_schedule(r) for r in rows]

    def get_schedule(self, schedule_id: int) -> Schedule | None:
        with self.db.session() as s:
            row = s.get(ScheduleRow, schedule_id)
            return None if row is None else _schedule(row)

    def create_schedule(self, fields: ScheduleFields, *, created_by: str | None = None) -> Schedule:
        """A new schedule; nothing at or before now fires (``handled_until`` = now)."""
        now = self._now_iso()
        row = ScheduleRow(
            **_schedule_values(fields),
            handled_until=now,
            created_by=created_by,
            created_at=now,
            updated_at=now,
        )
        with self.db.session() as s:
            s.add(row)
            s.flush()
            return _schedule(row)

    def update_schedule(self, schedule_id: int, fields: ScheduleFields) -> Schedule | None:
        """Replace what an admin edits; re-arms from now (a time moved into the past never fires)."""
        now = self._now_iso()
        with self.db.session() as s:
            row = s.get(ScheduleRow, schedule_id)
            if row is None:
                return None
            for name, value in _schedule_values(fields).items():
                setattr(row, name, value)
            row.handled_until = now
            row.updated_at = now
            s.add(row)
            s.flush()
            return _schedule(row)

    def set_schedule_enabled(self, schedule_id: int, enabled: bool) -> Schedule | None:
        """Enable or disable; enabling re-arms from now (what was due while off never fires)."""
        now = self._now_iso()
        with self.db.session() as s:
            row = s.get(ScheduleRow, schedule_id)
            if row is None:
                return None
            row.enabled = enabled
            if enabled:
                row.handled_until = now
            row.updated_at = now
            s.add(row)
            s.flush()
            return _schedule(row)

    def delete_schedule(self, schedule_id: int) -> bool:
        with self.db.session() as s:
            return s.exec(delete(ScheduleRow).where(col(ScheduleRow.id) == schedule_id)).rowcount > 0

    def record_schedule_run(
        self,
        schedule_id: int,
        *,
        handled_until: datetime,
        status: str,
        message: str | None,
        ran_at: datetime | None,
    ) -> bool:
        """Store an occurrence's outcome and move ``handled_until`` forward (never back)."""
        values: dict[str, Any] = {"last_status": status, "last_message": message}
        if ran_at is not None:
            values["last_run_at"] = utc_iso(ran_at)
        stamp = utc_iso(handled_until)
        with self.db.session() as s:
            row = s.get(ScheduleRow, schedule_id)
            if row is None:
                return False
            if stamp > row.handled_until:
                row.handled_until = stamp
            for name, value in values.items():
                setattr(row, name, value)
            s.add(row)
            return True
