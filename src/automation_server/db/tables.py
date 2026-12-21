"""SQLModel tables for the current schema (architecture §8.4; v2 added ``panel_controls.options``, v3
``schedules``).

Conventions:

- timestamps are UTC ISO-8601 strings written by :func:`automation_server.clock.utc_iso`;
- JSON columns are ``TEXT`` holding validated pydantic/JSON dumps;
- booleans are stored as 0/1 integers.

Only :mod:`automation_server.db.repo` reads or writes these tables. Python attribute names avoid
builtins (``min_value`` → column ``min``) but the SQL column names match the architecture exactly.
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    text,
)
from sqlmodel import Field, SQLModel

__all__ = [
    "ApiTokenRow",
    "AuditLogRow",
    "BindingRow",
    "ControlMemoryRow",
    "ControlOptionRow",
    "ControlRow",
    "DeviceRow",
    "PairingCodeRow",
    "PanelControlRow",
    "PanelRow",
    "PanelTokenRow",
    "PinRow",
    "ScheduleRow",
    "SessionRow",
    "SettingRow",
    "UserRow",
    "metadata",
]

metadata = SQLModel.metadata


def _text(*, nullable: bool = True, default: str | None = None) -> Column[str]:
    """A TEXT column; ``default`` becomes a SQL ``DEFAULT '<value>'`` (constants only)."""
    return Column(Text, nullable=nullable, server_default=None if default is None else text(f"'{default}'"))


class UserRow(SQLModel, table=True):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("role IN ('admin','operator')", name="ck_users_role"),)

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    username: str = Field(sa_column=Column(Text(collation="NOCASE"), nullable=False, unique=True))
    display_name: str | None = Field(default=None, sa_column=_text())
    role: str = Field(sa_column=_text(nullable=False))
    pw_hash: str = Field(sa_column=_text(nullable=False))
    active: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, server_default=text("1")))
    consecutive_failures: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default=text("0"))
    )
    created_at: str = Field(sa_column=_text(nullable=False))
    updated_at: str = Field(sa_column=_text(nullable=False))
    last_login_at: str | None = Field(default=None, sa_column=_text())
    password_changed_at: str | None = Field(default=None, sa_column=_text())


class SessionRow(SQLModel, table=True):
    __tablename__ = "sessions"

    sid_hash: str = Field(sa_column=Column(Text, primary_key=True))  # sha256(sid); raw sid only in cookie
    user_id: int = Field(
        sa_column=Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    )
    created_at: str = Field(sa_column=_text(nullable=False))
    last_seen_at: str = Field(sa_column=_text(nullable=False))
    expires_at: str = Field(sa_column=_text(nullable=False))
    ip: str | None = Field(default=None, sa_column=_text())
    user_agent: str | None = Field(default=None, sa_column=_text())


class DeviceRow(SQLModel, table=True):
    __tablename__ = "devices"

    id: str = Field(sa_column=Column(Text, primary_key=True))
    name: str = Field(sa_column=_text(nullable=False))
    driver: str = Field(sa_column=_text(nullable=False))
    enabled: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, server_default=text("1")))
    group_label: str | None = Field(default=None, sa_column=_text())  # kiosk status-chip group (§11.2)
    config: str = Field(default="{}", sa_column=_text(nullable=False, default="{}"))
    secret_ref: str | None = Field(default=None, sa_column=_text())
    created_at: str = Field(sa_column=_text(nullable=False))
    updated_at: str = Field(sa_column=_text(nullable=False))


class ControlRow(SQLModel, table=True):
    __tablename__ = "controls"
    __table_args__ = (CheckConstraint("kind IN ('scene_group','level','mute')", name="ck_controls_kind"),)

    id: str = Field(sa_column=Column(Text, primary_key=True))
    kind: str = Field(sa_column=_text(nullable=False))
    label: str = Field(sa_column=_text(nullable=False))
    icon: str | None = Field(default=None, sa_column=_text())
    params: str = Field(default="{}", sa_column=_text(nullable=False, default="{}"))
    created_at: str = Field(sa_column=_text(nullable=False))
    updated_at: str = Field(sa_column=_text(nullable=False))


class ControlOptionRow(SQLModel, table=True):
    __tablename__ = "control_options"
    __table_args__ = (UniqueConstraint("control_id", "key", name="uq_control_options_control_key"),)

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    control_id: str = Field(
        sa_column=Column(Text, ForeignKey("controls.id", ondelete="CASCADE"), nullable=False)
    )
    key: str = Field(sa_column=_text(nullable=False))
    label: str = Field(sa_column=_text(nullable=False))
    icon: str | None = Field(default=None, sa_column=_text())
    confirm: str = Field(default="none", sa_column=_text(nullable=False, default="none"))
    position: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default=text("0")))


class BindingRow(SQLModel, table=True):
    __tablename__ = "bindings"
    __table_args__ = (CheckConstraint("role IN ('both','command','feedback')", name="ck_bindings_role"),)

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    control_id: str = Field(
        sa_column=Column(Text, ForeignKey("controls.id", ondelete="CASCADE"), nullable=False)
    )
    option_id: int | None = Field(  # NULL for level/mute
        default=None,
        sa_column=Column(Integer, ForeignKey("control_options.id", ondelete="CASCADE"), nullable=True),
    )
    device_id: str = Field(
        sa_column=Column(Text, ForeignKey("devices.id", ondelete="RESTRICT"), nullable=False)
    )
    address: str = Field(sa_column=_text(nullable=False))
    role: str = Field(default="both", sa_column=_text(nullable=False, default="both"))
    min_value: float = Field(
        default=0.0, sa_column=Column("min", Float, nullable=False, server_default=text("0"))
    )
    max_value: float = Field(
        default=1.0, sa_column=Column("max", Float, nullable=False, server_default=text("1"))
    )
    params: str = Field(default="{}", sa_column=_text(nullable=False, default="{}"))
    position: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default=text("0")))


class PanelRow(SQLModel, table=True):
    __tablename__ = "panels"
    __table_args__ = (
        CheckConstraint("theme IN ('dark','light','system')", name="ck_panels_theme"),
        CheckConstraint("auth_mode IN ('pairing','allowlist','open')", name="ck_panels_auth_mode"),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    slug: str = Field(sa_column=Column(Text, nullable=False, unique=True))
    name: str = Field(sa_column=_text(nullable=False))
    theme: str = Field(default="dark", sa_column=_text(nullable=False, default="dark"))
    auth_mode: str | None = Field(default=None, sa_column=_text())  # NULL = site default
    allowed_cidrs: str = Field(default="[]", sa_column=_text(nullable=False, default="[]"))
    settings: str = Field(default="{}", sa_column=_text(nullable=False, default="{}"))
    created_at: str = Field(sa_column=_text(nullable=False))
    updated_at: str = Field(sa_column=_text(nullable=False))


class PanelControlRow(SQLModel, table=True):
    __tablename__ = "panel_controls"
    __table_args__ = (
        PrimaryKeyConstraint("panel_id", "control_id", "section", name="pk_panel_controls"),
        CheckConstraint("section IN ('main','advanced')", name="ck_panel_controls_section"),
    )

    panel_id: int = Field(
        sa_column=Column(Integer, ForeignKey("panels.id", ondelete="CASCADE"), nullable=False)
    )
    control_id: str = Field(
        sa_column=Column(Text, ForeignKey("controls.id", ondelete="CASCADE"), nullable=False)
    )
    section: str = Field(sa_column=_text(nullable=False))
    position: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default=text("0")))
    max_level: float | None = Field(default=None, sa_column=Column(Float, nullable=True))
    mute_control_id: str | None = Field(
        default=None,
        sa_column=Column(Text, ForeignKey("controls.id", ondelete="SET NULL"), nullable=True),
    )
    label_override: str | None = Field(default=None, sa_column=_text())
    options: str | None = Field(default=None, sa_column=_text())
    """Schema v2: JSON list of option keys the placement shows (a scene group's look filter); NULL =
    every option. Keys, not ``control_options.id``: option rows are re-inserted on every control save."""


class PanelTokenRow(SQLModel, table=True):
    """Pairing credentials (revocable)."""

    __tablename__ = "panel_tokens"

    id: str = Field(sa_column=Column(Text, primary_key=True))
    panel_id: int = Field(
        sa_column=Column(Integer, ForeignKey("panels.id", ondelete="CASCADE"), nullable=False)
    )
    secret_hash: str = Field(sa_column=_text(nullable=False))
    created_at: str = Field(sa_column=_text(nullable=False))
    last_seen_at: str | None = Field(default=None, sa_column=_text())
    last_ip: str | None = Field(default=None, sa_column=_text())
    user_agent: str | None = Field(default=None, sa_column=_text())
    revoked_at: str | None = Field(default=None, sa_column=_text())


class PairingCodeRow(SQLModel, table=True):
    __tablename__ = "pairing_codes"

    code_hash: str = Field(sa_column=Column(Text, primary_key=True))
    panel_id: int = Field(
        sa_column=Column(Integer, ForeignKey("panels.id", ondelete="CASCADE"), nullable=False)
    )
    created_by: int | None = Field(
        default=None, sa_column=Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    )
    expires_at: str = Field(sa_column=_text(nullable=False))
    used_at: str | None = Field(default=None, sa_column=_text())


class PinRow(SQLModel, table=True):
    """v1: one ``site`` row plus optional per-panel overrides."""

    __tablename__ = "pins"
    __table_args__ = (CheckConstraint("scope IN ('site','panel')", name="ck_pins_scope"),)

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    scope: str = Field(sa_column=_text(nullable=False))
    panel_id: int | None = Field(
        default=None, sa_column=Column(Integer, ForeignKey("panels.id", ondelete="CASCADE"), nullable=True)
    )
    label: str = Field(default="default", sa_column=_text(nullable=False, default="default"))
    pin_hash: str = Field(sa_column=_text(nullable=False))
    created_at: str = Field(sa_column=_text(nullable=False))
    rotated_at: str | None = Field(default=None, sa_column=_text())


class SettingRow(SQLModel, table=True):
    __tablename__ = "settings"

    key: str = Field(sa_column=Column(Text, primary_key=True))
    value: str = Field(sa_column=_text(nullable=False))  # JSON
    updated_at: str = Field(sa_column=_text(nullable=False))
    updated_by: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))


class ControlMemoryRow(SQLModel, table=True):
    """Last commanded value of ``reassert_on`` controls (architecture §6.2); written at most every 2 s."""

    __tablename__ = "control_memory"

    control_id: str = Field(
        sa_column=Column(Text, ForeignKey("controls.id", ondelete="CASCADE"), primary_key=True)
    )
    value: str = Field(sa_column=_text(nullable=False))  # JSON value
    updated_at: str = Field(sa_column=_text(nullable=False))


class AuditLogRow(SQLModel, table=True):
    __tablename__ = "audit_log"
    __table_args__ = (
        CheckConstraint(
            "actor_type IN ('user','panel','api','system','device')", name="ck_audit_log_actor_type"
        ),
        Index("audit_ts", "ts"),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    ts: str = Field(sa_column=_text(nullable=False))
    actor_type: str = Field(sa_column=_text(nullable=False))
    actor_id: str | None = Field(default=None, sa_column=_text())
    action: str = Field(sa_column=_text(nullable=False))
    target: str | None = Field(default=None, sa_column=_text())
    detail: str = Field(default="{}", sa_column=_text(nullable=False, default="{}"))
    ip: str | None = Field(default=None, sa_column=_text())


class ApiTokenRow(SQLModel, table=True):
    """Reserved for v1.1; created now so no migration is needed."""

    __tablename__ = "api_tokens"

    id: str = Field(sa_column=Column(Text, primary_key=True))
    label: str = Field(sa_column=_text(nullable=False))
    secret_hash: str = Field(sa_column=_text(nullable=False))
    scopes: str = Field(default="[]", sa_column=_text(nullable=False, default="[]"))
    created_by: int | None = Field(
        default=None, sa_column=Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    )
    created_at: str = Field(sa_column=_text(nullable=False))
    last_used_at: str | None = Field(default=None, sa_column=_text())
    revoked_at: str | None = Field(default=None, sa_column=_text())


class ScheduleRow(SQLModel, table=True):
    """Schema v3: a timed command (``core.schedules``): select a look or set a mute at a date and time,
    once or on chosen weekdays. ``control_id`` is deliberately **not** a foreign key: a seed import that
    drops the control must not delete the schedule silently; it shows "Needs setup" instead."""

    __tablename__ = "schedules"
    __table_args__ = (CheckConstraint("repeat IN ('once','weekly')", name="ck_schedules_repeat"),)

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    name: str = Field(sa_column=_text(nullable=False))
    enabled: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, server_default=text("1")))
    control_id: str = Field(sa_column=_text(nullable=False))
    value: str = Field(sa_column=_text(nullable=False))  # JSON: option key (str) or mute (bool)
    repeat: str = Field(sa_column=_text(nullable=False))
    on_date: str | None = Field(default=None, sa_column=_text())  # YYYY-MM-DD, repeat = once
    days: str = Field(default="[]", sa_column=_text(nullable=False, default="[]"))  # JSON weekdays, 0 = Mon
    at_time: str = Field(sa_column=_text(nullable=False))  # HH:MM, site local time
    start_date: str | None = Field(default=None, sa_column=_text())  # weekly: first day (inclusive)
    end_date: str | None = Field(default=None, sa_column=_text())  # weekly: last day (inclusive)
    handled_until: str = Field(sa_column=_text(nullable=False))
    """UTC: every occurrence at or before this instant is done (run, failed or missed)."""
    last_run_at: str | None = Field(default=None, sa_column=_text())
    last_status: str | None = Field(default=None, sa_column=_text())  # ok | warning | failed | missed
    last_message: str | None = Field(default=None, sa_column=_text())
    created_by: str | None = Field(default=None, sa_column=_text())
    created_at: str = Field(sa_column=_text(nullable=False))
    updated_at: str = Field(sa_column=_text(nullable=False))
