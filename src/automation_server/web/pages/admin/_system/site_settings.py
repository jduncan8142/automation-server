"""The DB site settings (architecture §8.4): field metadata, validation, rendering and saving.

Admin → Settings edits all of them; Admin → Security edits the elevation timeouts too. Both go through
:func:`parse` (whole numbers inside ``db.repo.SETTING_BOUNDS``; ``elevation.idle_s`` may not exceed
``elevation.absolute_s``, checked against the *merged* values) and :func:`save`.

**Saving.** Every form carries the values it was rendered with (:func:`BaseInput`, a hidden ``base``).
:func:`save` writes only the fields the user actually changed against that baseline, so a tab left open
never puts back what someone saved elsewhere meanwhile; when a field the user changed was *also*
changed elsewhere it refuses with :class:`SettingsConflict` (the form shows the new value and a second
save applies the user's). Read, compare and write happen under one lock in a worker thread, and the
idle ≤ absolute rule is checked again there against the stored values. Then it pushes the merged
settings into the live services (``AuthServices.apply_settings``), reloads the control service, tells
kiosks to reload when a ``panel.*`` timing changed (they read the timings when the page renders), and
audits one ``config_changed`` row listing every change — written even when applying fails (with the
error), since the database already changed.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any, Final

import anyio
from fasthtml.common import Div, Input, Span
from starlette.datastructures import FormData
from starlette.requests import HTTPConnection

from automation_server.auth.sessions import UserSession
from automation_server.db.repo import DEFAULT_SETTINGS, SETTING_BOUNDS
from automation_server.services import Services
from automation_server.web.components.forms import NumberInput
from automation_server.web.pages.admin._system.common import audit, duration_text

__all__ = [
    "ELEVATION_KEYS",
    "FIELDS",
    "BaseInput",
    "SettingField",
    "SettingInput",
    "SettingsConflict",
    "changed_by_user",
    "field_id",
    "parse",
    "read_base",
    "save",
    "shown_value",
]


@dataclass(frozen=True, slots=True)
class SettingField:
    key: str
    label: str
    unit: str
    """Shown after the input: ``s``, ``digits``, ``tries``, ``days``."""
    hint: str
    seconds: bool = False
    """The value is a duration in seconds (a live "= 2 min" hint is shown)."""


FIELDS: Final[tuple[SettingField, ...]] = (
    SettingField(
        "panel.dim_after_s",
        "Dim the screen after",
        "s",
        "Kiosks show the sleep overlay after this long without a touch.",
        seconds=True,
    ),
    SettingField(
        "panel.idle_return_s",
        "Back to main page after",
        "s",
        "An open advanced page or sheet returns to the main page after this long idle.",
        seconds=True,
    ),
    SettingField(
        "elevation.idle_s",
        "Idle lock",
        "s",
        "The advanced page locks again after this long without an advanced command or touch.",
        seconds=True,
    ),
    SettingField(
        "elevation.absolute_s",
        "Hard lock",
        "s",
        "It locks at the latest after this long, however busy the panel is. The idle lock can't be longer.",
        seconds=True,
    ),
    SettingField(
        "pin.length",
        "PIN length",
        "digits",
        "Kiosk PIN pads take exactly this many digits.",
    ),
    SettingField(
        "pin.free_attempts",
        "Free PIN attempts",
        "tries",
        "Wrong PINs allowed per kiosk before it must wait (30 s, doubling to 15 min).",
    ),
    SettingField(
        "audit.retention_days",
        "Keep audit entries for",
        "days",
        "Older entries are deleted by the hourly housekeeping.",
    ),
)
FIELDS_BY_KEY: Final = {f.key: f for f in FIELDS}
ELEVATION_KEYS: Final = ("elevation.idle_s", "elevation.absolute_s")
_LOCK: Final = threading.Lock()
"""Serializes read-compare-write of the settings (Security and Settings may save at once)."""
NBSP: Final = "\u00a0"
THIN: Final = "\u2009"


class SettingsConflict(Exception):
    """A save was refused; ``errors`` by setting key (shown on the form)."""

    def __init__(self, errors: Mapping[str, str]) -> None:
        super().__init__("; ".join(errors.values()))
        self.errors = dict(errors)


def field_id(key: str) -> str:
    """``panel.dim_after_s`` → ``set-panel-dim-after-s`` (the input's id; also its form name)."""
    return "set-" + key.replace(".", "-").replace("_", "-")


def _nb(text: str) -> str:
    """Keep a number and its unit together (``5 s``, ``1 h``) when the text wraps."""
    return text.replace(" ", NBSP)


def shown_value(key: str, value: Any) -> str:
    """A stored value as people read it: ``2 min``, ``6 digits``."""
    field = FIELDS_BY_KEY[key]
    if field.seconds and isinstance(value, int | float):
        return _nb(duration_text(value))
    return _nb(f"{value} {field.unit}")


def _bounds_text(field: SettingField, low: int, high: int) -> str:
    if field.seconds:
        return f"{_nb(duration_text(low))}{THIN}–{THIN}{_nb(duration_text(high))}"
    return f"{low}{THIN}–{THIN}{high}{NBSP}{field.unit}"


def SettingInput(
    key: str, value: Any, *, error: str | None = None, readonly: bool = False, note: Any = None
) -> Any:
    """The number field for one setting: bounds and default in the hint, a live duration read-out.
    ``readonly`` with ``note`` (shown instead of the usual hint) for a setting changed elsewhere."""
    field = FIELDS_BY_KEY[key]
    low, high = SETTING_BOUNDS[key]
    default = DEFAULT_SETTINGS[key]
    fid = field_id(key)
    extra: dict[str, Any] = {"data_duration": f"{fid}-duration"} if field.seconds else {}
    if readonly:
        extra["readonly"] = True
    hint: Any = (
        note
        if note is not None
        else f"{field.hint} {_bounds_text(field, low, high)}; default {shown_value(key, default)}."
    )
    control = NumberInput(
        fid,
        label=field.label,
        value=value,
        min=low,
        max=high,
        step=1,
        unit=field.unit,
        hint=hint,
        error=error,
        required=True,
        id=fid,
        **extra,
    )
    if not field.seconds:
        return control
    try:
        readout = duration_text(float(value))
    except (TypeError, ValueError):
        readout = ""
    return Div(
        control,
        Span(readout, id=f"{fid}-duration", cls="sys-duration", aria_live="polite"),
        cls="sys-setting",
    )


def parse(
    form: FormData | Mapping[str, Any], keys: Iterable[str], current: Mapping[str, Any]
) -> tuple[dict[str, int], dict[str, str]]:
    """``(values, errors)`` for ``keys`` from a submitted form (errors by setting key)."""
    values: dict[str, int] = {}
    errors: dict[str, str] = {}
    for key in keys:
        field = FIELDS_BY_KEY[key]
        raw = str(form.get(field_id(key), "") or "").strip()
        if not raw:
            errors[key] = "Enter a value."
            continue
        try:
            value = int(raw)
        except ValueError:
            errors[key] = "Enter a whole number."
            continue
        low, high = SETTING_BOUNDS[key]
        if not low <= value <= high:
            errors[key] = f"Use {_bounds_text(field, low, high)}."
            continue
        values[key] = value
    merged = {**current, **values}
    idle, absolute = merged.get("elevation.idle_s"), merged.get("elevation.absolute_s")
    if (
        isinstance(idle, int)
        and isinstance(absolute, int)
        and idle > absolute
        and not {"elevation.idle_s", "elevation.absolute_s"} & set(errors)
    ):
        message = _idle_message(absolute)
        errors["elevation.idle_s"] = message
        values.pop("elevation.idle_s", None)
    return values, errors


def _idle_message(absolute: Any) -> str:
    return f"Must not be longer than the hard lock ({shown_value('elevation.absolute_s', absolute)})."


def BaseInput(values: Mapping[str, Any], keys: Iterable[str]) -> Any:
    """The hidden ``base`` field: the stored values this form was rendered with (see the module
    docstring)."""
    base = {k: values[k] for k in keys if isinstance(values.get(k), int)}
    return Input(type="hidden", name="base", value=json.dumps(base, separators=(",", ":")))


def read_base(form: FormData | Mapping[str, Any], keys: Iterable[str]) -> dict[str, int] | None:
    """The submitted baseline, or None when it is missing or malformed (then every submitted value
    counts as a change against what is stored)."""
    try:
        data = json.loads(str(form.get("base") or ""))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    base: dict[str, int] = {}
    for key in keys:
        value = data.get(key)
        if type(value) is not int:  # bool is an int subclass and never a setting value
            return None
        base[key] = value
    return base


def changed_by_user(
    values: Mapping[str, int], base: Mapping[str, int] | None, current: Mapping[str, Any]
) -> set[str]:
    """The keys whose submitted value differs from what the form showed (from what is stored without
    a baseline)."""
    reference = base if base is not None else current
    return {k for k, v in values.items() if reference.get(k, current.get(k)) != v}


def _commit(
    svc: Services, user_id: int, values: Mapping[str, int], base: Mapping[str, int] | None
) -> tuple[dict[str, tuple[Any, int]], dict[str, Any]]:
    """Read, compare and write under the lock (worker thread): ``(changes, merged settings)``."""
    with _LOCK:
        current = svc.repo.get_settings()
        wanted = {k: values[k] for k in changed_by_user(values, base, current)}
        if base is not None:
            moved = {k: current.get(k) for k in wanted if k in base and current.get(k) != base[k]}
            if moved:
                raise SettingsConflict(
                    {
                        k: f"Changed to {shown_value(k, now)} elsewhere since you opened this page. "
                        "Save again to use your value."
                        for k, now in moved.items()
                    }
                )
        changes = {k: (current.get(k), v) for k, v in wanted.items() if current.get(k) != v}
        merged = {**current, **{k: new for k, (_, new) in changes.items()}}
        idle, absolute = merged.get("elevation.idle_s"), merged.get("elevation.absolute_s")
        if isinstance(idle, int) and isinstance(absolute, int) and idle > absolute:
            raise SettingsConflict({"elevation.idle_s": _idle_message(absolute)})
        if changes:
            svc.repo.set_settings({k: new for k, (_, new) in changes.items()}, updated_by=user_id)
        return changes, merged


async def save(
    svc: Services,
    conn: HTTPConnection,
    user: UserSession,
    values: Mapping[str, int],
    *,
    area: str,
    base: Mapping[str, int] | None = None,
) -> dict[str, tuple[Any, int]]:
    """Store the settings the user changed and apply them live (see the module docstring).

    Returns ``{key: (old, new)}`` (empty when nothing changed). Raises :class:`SettingsConflict` (a
    field changed elsewhere meanwhile, or idle > absolute against the stored values) and ``ValueError``
    when the repository refuses a value (only possible if bounds changed between :func:`parse` and now).
    """
    changes, merged = await anyio.to_thread.run_sync(partial(_commit, svc, user.user_id, values, base))
    if not changes:
        return {}
    detail: dict[str, Any] = {
        "area": area,
        "changes": {k: {"from": old, "to": new} for k, (old, new) in changes.items()},
    }
    try:
        svc.auth.apply_settings(merged)
        await svc.controls.reload()
        if any(key.startswith("panel.") for key in changes):
            svc.hub.publish_reload()
    except Exception as exc:
        detail["apply_error"] = f"{type(exc).__name__}: {exc}"[:200]
        raise
    finally:  # the database changed: audit it even when applying it live failed
        audit(svc, conn, user, "config_changed", target="settings", detail=detail)
    return changes
