"""The device form, generated from the driver's ``config_model`` (architecture §5.2, §11.5).

:func:`field_specs` reads a pydantic model's fields — ``bool`` → switch, ``int``/``float`` → number
(with ``ge``/``gt``/``le``/``lt`` shown as a range and a unit taken from the name: ``_s`` seconds,
``_ms`` milliseconds, ``_hz`` hertz), ``str`` → text (length/pattern), ``Literal``/``Enum`` → select,
``list``/``tuple`` → one entry per line; ``Optional`` fields may be left empty. Defaults are shown as
placeholders and stored values only where they differ from the default (``exclude_defaults``), so a
later release can change a default. ``health_from`` becomes a picker of the other devices.

**Secrets** never go into the form or the DB: the device's ``secret`` field accepts only a reference —
``file:<name>`` (a file under ``secrets/``) or ``env:AUTOMATION_SECRET_<NAME>`` — and a value that is
not a reference is rejected *and never echoed back* (it could be the password itself) — on every path
that re-renders the form, edit operations included (:func:`scrub`). Credentials typed into a URL
(``ws://user:pw@host``) are dropped from the re-rendered value the same way. The Credentials card is
shown only for drivers that log in (:data:`SECRET_DRIVERS`), for plugin drivers, and whenever a
reference is already set.

Probabilities (``drop_rate``) are shown and typed in % and stored as 0..1.
"""

from __future__ import annotations

import enum
import math
import re
import types
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any, Final, Literal, Union, get_args, get_origin
from urllib.parse import urlsplit, urlunsplit

from fasthtml.common import (
    Datalist,
    Details,
    Div,
    Fieldset,
    Form,
    Input,
    Label,
    Option,
    P,
    Span,
    Summary,
    Textarea,
)
from fasthtml.common import Select as SelectEl
from pydantic import BaseModel, ValidationError
from pydantic_core import PydanticUndefined
from starlette.datastructures import FormData

from automation_server.core.model import SECRET_REF_RE, Device
from automation_server.web.components.forms import ErrorItem, ErrorSummary, Field
from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Btn, Card
from automation_server.web.components.toggles import Switch
from automation_server.web.pages.admin._config.common import IssueList, text_field

__all__ = [
    "DRIVER_INFO",
    "FORM_ID",
    "SECRET_DRIVERS",
    "DeviceForm",
    "DeviceValues",
    "FieldSpec",
    "field_specs",
    "parse_config",
    "scrub",
    "secret_error",
    "values_from_device",
    "values_from_form",
]

FORM_ID: Final = "device-form"
DRIVER_INFO: Final[Mapping[str, tuple[str, str, str]]] = {
    "x32.osc": (
        "Behringer X32 / Midas M32",
        "Mixing console over OSC (UDP 10023): faders, mutes, scenes.",
        "sliders-vertical",
    ),
    "qlcplus.ws": (
        "QLC+ web API",
        "WebSocket read-back of running functions, discovery and the Grand Master.",
        "activity",
    ),
    "qlcplus.osc": (
        "QLC+ OSC input",
        "Fires Virtual Console buttons and sliders through OSC paths.",
        "lightbulb",
    ),
    "shelly.rpc": (
        "Shelly smart plug / relay",
        "Shelly Gen2+ local RPC (WebSocket): on/off of a plug or relay output, with live feedback.",
        "power",
    ),
    "sim": ("Simulator", "An in-process simulated device for demos, training and tests.", "cpu"),
}
"""``driver kind → (name, one-line description, icon)``; other kinds (entry points) show their kind."""
PRIMARY: Final = frozenset(
    {
        "host",
        "port",
        "url",
        "username",
        "health_from",
        "feedback_port",
        "pulse_hold_s",
        "latency_ms",
        "drop_rate",
        "start_offline",
        "connected_socket",
    }
)
UNITS: Final = (("_ms", "ms"), ("_hz", "Hz"), ("_s", "s"))
WORDS: Final[Mapping[str, str]] = {"url": "URL", "ip": "IP", "osc": "OSC", "gm": "GM", "ws": "WebSocket"}
LABELS: Final[Mapping[str, str]] = {
    "fader_hz": "Fader update rate",
    "level_hz": "Level update rate",
    "keepalive_s": "Keep-alive interval",
    "poll_s": "Poll interval",
}
"""Field labels clearer than the generated ones (the unit still comes from the name)."""
PERCENT_FIELDS: Final = frozenset({"drop_rate"})
"""0..1 probabilities shown and typed as 0–100 %."""
SECRET_DRIVERS: Final = frozenset({"qlcplus.ws", "shelly.rpc"})
"""Built-in drivers that log in with the device's secret."""
REFERENCE_HELP: Final = (
    "A reference, never the secret itself: file:<name> for a file under the data directory's secrets/, "
    "or env:AUTOMATION_SECRET_<NAME>. Only drivers that log in (the QLC+ web API, a Shelly with a "
    "password) use it."
)
_MISSING: Final = object()
FieldKind = Literal["bool", "int", "float", "str", "choice", "list"]


# --------------------------------------------------------------------------- specs
@dataclass(frozen=True, slots=True)
class FieldSpec:
    name: str
    label: str
    kind: FieldKind
    required: bool
    optional: bool
    default: Any
    unit: str | None = None
    choices: tuple[str, ...] = ()
    ge: float | None = None
    gt: float | None = None
    le: float | None = None
    lt: float | None = None
    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None
    scale: float = 1.0
    """Shown value = stored value × scale (100 for probabilities shown in %)."""

    @property
    def primary(self) -> bool:
        return self.required or self.name in PRIMARY

    def hint(self) -> str:
        parts: list[str] = []
        low = self.ge if self.ge is not None else self.gt
        high = self.le if self.le is not None else self.lt
        unit = f" {self.unit}" if self.unit else ""
        if self.kind in ("int", "float") and (low is not None or high is not None):
            if low is not None and high is not None:
                parts.append(f"{_fmt(low)}–{_fmt(high)}{unit}")
            elif low is not None:
                parts.append(
                    f"at least {_fmt(low)}{unit}" if self.ge is not None else f"above {_fmt(low)}{unit}"
                )
            elif high is not None:
                parts.append(f"at most {_fmt(high)}{unit}")
        if self.kind == "list":
            parts.append("one per line")
        if not self.required and self.default not in (None, _MISSING, "", (), []):
            shown = ("on" if self.default else "off") if self.kind == "bool" else _fmt(self.default)
            parts.append(f"default {shown}{unit if self.kind != 'bool' else ''}")
        elif self.optional and not self.required:
            parts.append("optional")
        return " · ".join(parts)


def _fmt(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, list | tuple):
        return ", ".join(str(v) for v in value)
    return str(value)


def _label(name: str) -> tuple[str, str | None]:
    unit = None
    full = name
    for suffix, word in UNITS:
        if name.endswith(suffix):
            name, unit = name[: -len(suffix)], word
            break
    if full in LABELS:
        return LABELS[full], unit
    words = [WORDS.get(w, w) for w in name.split("_") if w]
    text = " ".join(words)
    return (text[:1].upper() + text[1:]) if text else name, unit


def _unwrap(annotation: Any) -> tuple[Any, bool]:
    optional = False
    while True:
        origin = get_origin(annotation)
        if origin is Annotated:
            annotation = get_args(annotation)[0]
            continue
        if origin in (Union, types.UnionType):
            args = [a for a in get_args(annotation) if a is not type(None)]
            optional = optional or len(args) < len(get_args(annotation))
            if len(args) == 1:
                annotation = args[0]
                continue
        return annotation, optional


def _constraint(metadata: Sequence[Any], attr: str) -> Any:
    for item in metadata:
        value = getattr(item, attr, None)
        if value is not None:
            return value
    return None


def field_specs(model: type[BaseModel]) -> list[FieldSpec]:
    specs: list[FieldSpec] = []
    for name, info in model.model_fields.items():
        annotation, optional = _unwrap(info.annotation)
        origin = get_origin(annotation)
        kind: FieldKind = "str"
        choices: tuple[str, ...] = ()
        if annotation is bool:
            kind = "bool"
        elif annotation is int:
            kind = "int"
        elif annotation is float:
            kind = "float"
        elif origin is Literal:
            kind, choices = "choice", tuple(str(a) for a in get_args(annotation))
        elif isinstance(annotation, type) and issubclass(annotation, enum.Enum):
            kind, choices = "choice", tuple(str(m.value) for m in annotation)
        elif origin in (list, tuple, set, frozenset) or annotation in (list, tuple, set, frozenset):
            kind = "list"
        required = info.is_required()
        default = _MISSING if required else info.get_default(call_default_factory=True)
        if default is PydanticUndefined:
            default = _MISSING
        label, unit = _label(name)
        meta = list(info.metadata)
        bounds = {attr: _constraint(meta, attr) for attr in ("ge", "gt", "le", "lt")}
        scale = 1.0
        if name in PERCENT_FIELDS and kind == "float":
            scale, unit = 100.0, "%"
            bounds = {k: (None if v is None else v * scale) for k, v in bounds.items()}
            if isinstance(default, int | float) and not isinstance(default, bool):
                default = default * scale
        specs.append(
            FieldSpec(
                name=name,
                label=label,
                kind=kind,
                required=required,
                optional=optional,
                default=default,
                unit=unit,
                choices=choices,
                ge=bounds["ge"],
                gt=bounds["gt"],
                le=bounds["le"],
                lt=bounds["lt"],
                min_length=_constraint(meta, "min_length"),
                max_length=_constraint(meta, "max_length"),
                pattern=_constraint(meta, "pattern"),
                scale=scale,
            )
        )
    return specs


# --------------------------------------------------------------------------- values
@dataclass(slots=True)
class DeviceValues:
    id: str = ""
    name: str = ""
    driver: str = "sim"
    enabled: bool = True
    group: str = ""
    secret: str = ""
    config: dict[str, Any] = field(default_factory=dict)
    """Raw field values: stored config values, or the strings typed into the form."""


def values_from_device(device: Device) -> DeviceValues:
    return DeviceValues(
        id=device.id,
        name=device.name,
        driver=device.driver,
        enabled=device.enabled,
        group=device.group or "",
        secret=device.secret or "",
        config=dict(device.config),
    )


def values_from_form(form: FormData, *, fixed_id: str | None = None) -> DeviceValues:
    config: dict[str, Any] = {}
    for key, value in form.multi_items():
        if key.startswith("cfg-") and isinstance(value, str):
            config[key[4:]] = value.strip()[:2000]
    return DeviceValues(
        id=fixed_id if fixed_id is not None else text_field(form, "id", max_len=80),
        name=text_field(form, "name", max_len=120),
        driver=text_field(form, "driver", max_len=64),
        enabled=form.get("enabled") == "on",
        group=text_field(form, "group", max_len=120),
        secret=text_field(form, "secret", max_len=200),
        config=config,
    )


def parse_config(
    model: type[BaseModel], specs: Sequence[FieldSpec], raw: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """Form strings → validated config (non-default values only), or None and field errors."""
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for spec in specs:
        value = raw.get(spec.name)
        if spec.kind == "bool":
            if value is not None:  # the form always posts "off" (hidden input) or "on"; absent = default
                values[spec.name] = value in ("on", True, "true")
            continue
        text = value.strip() if isinstance(value, str) else ("" if value is None else str(value))
        if not text:
            if spec.required:
                errors[spec.name] = "Required"
            continue
        try:
            if spec.kind == "int":
                values[spec.name] = int(text)
            elif spec.kind == "float":
                number = float(text.replace(",", ".").removesuffix("%").strip())
                if not math.isfinite(number):
                    raise ValueError
                if spec.scale != 1.0:
                    low, high = (
                        spec.ge if spec.ge is not None else 0.0,
                        spec.le if spec.le is not None else 100.0,
                    )
                    if not low <= number <= high:
                        errors[spec.name] = f"Enter {_fmt(low)}–{_fmt(high)} {spec.unit or ''}".strip()
                        continue
                    number /= spec.scale
                values[spec.name] = number
            elif spec.kind == "list":
                values[spec.name] = [part.strip() for part in re.split(r"[\n,]+", text) if part.strip()]
            elif spec.kind == "choice" and text not in spec.choices:
                errors[spec.name] = "Pick one of the options"
            else:
                values[spec.name] = text
        except ValueError:
            errors[spec.name] = "Enter a whole number" if spec.kind == "int" else "Enter a number"
    if errors:
        return None, errors
    try:
        config = model.model_validate(values)
    except ValidationError as exc:
        for err in exc.errors(include_url=False, include_input=False):
            loc = str(err["loc"][0]) if err["loc"] else "__all__"
            message = str(err["msg"]).removeprefix("Value error, ")
            errors.setdefault(loc, message[:1].upper() + message[1:])
        return None, errors
    return config.model_dump(mode="json", exclude_defaults=True), {}


def _strip_password(value: str) -> str:
    """``ws://user:pw@host/x`` → ``ws://user@host/x`` (other text unchanged)."""
    if "://" not in value or "@" not in value:
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        return value
    if parts.password is None:
        return value
    netloc = parts.netloc.rsplit("@", 1)
    user = (parts.username or "") + "@"
    return urlunsplit(parts._replace(netloc=user + netloc[-1]))


def scrub(values: DeviceValues) -> str | None:
    """Make typed values safe to render back: a secret that is not a reference is dropped (it may be the
    password itself) and passwords typed into URLs are removed. Returns the secret's error, if any."""
    message = secret_error(values.secret)
    if message:
        values.secret = ""
    for key, value in values.config.items():
        if isinstance(value, str):
            values.config[key] = _strip_password(value)
    return message


def secret_error(secret: str) -> str | None:
    """None when ``secret`` is empty or a valid reference; otherwise why it is refused."""
    if not secret or SECRET_REF_RE.fullmatch(secret):
        return None
    return (
        "Enter a reference such as file:qlc_web_password or env:AUTOMATION_SECRET_QLC — "
        "never the password itself (it was not saved)."
    )


# --------------------------------------------------------------------------- rendering
def _field_error(errors: Mapping[str, str], key: str, field_id: str) -> Any:
    if key not in errors:
        return ""
    return P(Icon("alert-circle"), Span(errors[key]), cls="field-error", id=f"{field_id}-error")


def _described(field_id: str, *, hint: bool, error: bool) -> dict[str, Any]:
    ids = ([f"{field_id}-hint"] if hint else []) + ([f"{field_id}-error"] if error else [])
    return {"aria_describedby": " ".join(ids) or None, "aria_invalid": "true" if error else None}


def _shown(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list | tuple):
        return "\n".join(str(v) for v in value)
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _config_field(spec: FieldSpec, raw: Any, errors: Mapping[str, str], others: Sequence[Device]) -> Any:
    """One generated config field, wrapped in the design system's ``forms.Field``."""
    field_id = f"cfg-{spec.name}"
    if spec.scale != 1.0 and isinstance(raw, int | float) and not isinstance(raw, bool):
        raw = raw * spec.scale  # a stored value (form strings are already in display units)
    hint = spec.hint()
    error = errors.get(spec.name)
    placeholder = "" if spec.default in (_MISSING, None) else _fmt(spec.default)
    if spec.kind == "bool":
        checked = raw in ("on", True, "true") if raw is not None else bool(spec.default is True)
        return Div(
            Input(type="hidden", name=field_id, value="off"),  # the checkbox's "on" (after it) wins
            Switch(field_id, label=spec.label, checked=checked, id=field_id),
            P(hint, cls="hint", id=f"{field_id}-hint") if hint else "",
            _field_error(errors, spec.name, field_id),
            cls="field field-switch",
        )
    if spec.name == "health_from":
        hint = "Borrow another device's health (shown at most as Degraded)."
    attrs = _described(field_id, hint=bool(hint), error=bool(error))
    if spec.name == "health_from":
        options = [Option("None", value="", selected=not raw)]
        options += [Option(f"{d.name} · {d.id}", value=d.id, selected=raw == d.id) for d in others]
        if raw and all(d.id != raw for d in others):
            options.append(Option(f"{raw} (unknown)", value=str(raw), selected=True))
        control: Any = Div(
            SelectEl(*options, name=field_id, id=field_id, cls="input", **attrs),
            Icon("chevron-down", cls="icon select-chevron"),
            cls="select-wrap",
        )
    elif spec.kind == "choice":
        options = (
            []
            if spec.required
            else [Option(f"Default ({placeholder or 'none'})", value="", selected=not raw)]
        )
        options += [Option(c, value=c, selected=_shown(raw) == c) for c in spec.choices]
        control = Div(
            SelectEl(*options, name=field_id, id=field_id, cls="input", **attrs),
            Icon("chevron-down", cls="icon select-chevron"),
            cls="select-wrap",
        )
    elif spec.kind == "list":
        control = Textarea(
            _shown(raw),
            name=field_id,
            id=field_id,
            rows="3",
            cls="input mono-input",
            placeholder=placeholder,
            **attrs,
        )
    else:
        numeric = spec.kind in ("int", "float")
        input_el = Input(
            type="text",
            inputmode=("numeric" if spec.kind == "int" else "decimal") if numeric else None,
            name=field_id,
            id=field_id,
            value=_shown(raw),
            cls="input tnum"
            if numeric
            else ("input mono-input" if spec.name in ("host", "url") else "input"),
            placeholder=placeholder,
            required=spec.required,
            maxlength=str(spec.max_length) if spec.max_length else None,
            autocomplete="off",
            spellcheck="false",
            **attrs,
        )
        control = (
            Div(input_el, Span(spec.unit, cls="input-suffix", aria_hidden="true"), cls="input-group")
            if spec.unit
            else input_el
        )
    return Field(
        spec.label, control, field_id=field_id, hint=hint or None, error=error, required=spec.required
    )


def _driver_id(kind: str) -> str:
    return f"f-driver-{re.sub(r'[^a-z0-9_-]+', '-', kind.lower())}"


def _driver_choices(kinds: Sequence[str], value: str, *, url: str) -> Any:
    cards = []
    for kind in kinds:
        name, text, icon = DRIVER_INFO.get(kind, (kind, "A driver added by a plugin.", "server"))
        cards.append(
            Label(
                Input(
                    type="radio",
                    name="driver",
                    value=kind,
                    id=_driver_id(kind),  # focus survives the swap
                    checked=kind == value,
                    cls="choice-input",
                    hx_post=url,
                    hx_trigger="change",
                    hx_vals='{"op": "refresh"}',
                    hx_target=f"#{FORM_ID}",
                    hx_swap="outerHTML",
                    hx_sync=f"#{FORM_ID}:queue last",
                ),
                Span(Icon(icon), cls="choice-icon", aria_hidden="true"),
                Span(
                    Span(name, cls="choice-title"),
                    Span(kind, cls="choice-kind"),
                    Span(text, cls="choice-desc"),
                    cls="choice-text",
                ),
                cls="choice choice-icon-card",
            )
        )
    return Div(
        Span("Driver", cls="label", id="driver-label"),
        Div(*cards, cls="choices choices-2", role="radiogroup", aria_labelledby="driver-label"),
        cls="field field-wide",
    )


def DeviceForm(
    values: DeviceValues,
    specs: Sequence[FieldSpec],
    *,
    kinds: Sequence[str],
    others: Sequence[Device],
    groups: Sequence[str],
    url: str,
    editable: bool,
    creating: bool,
    errors: Mapping[str, str] | None = None,
    blocked: Sequence[Any] = (),
    secret_found: bool | None = None,
    dirty: bool = False,
) -> Any:
    errors = dict(errors or {})
    known = {s.name for s in specs}
    driver_target = _driver_id(values.driver if values.driver in kinds else kinds[0]) if kinds else None
    targets: dict[str, str | None] = {
        "id": "f-id",
        "name": "f-name",
        "driver": driver_target,
        "group": "f-group",
        "secret": "f-secret",
        "__all__": None,
    }
    general_errors: list[ErrorItem] = [(targets[k], m) for k, m in errors.items() if k in targets]
    config_errors = {k: m for k, m in errors.items() if k in known}
    summary = general_errors + [
        (f"cfg-{k}", f"{next(s.label for s in specs if s.name == k)}: {m}") for k, m in config_errors.items()
    ]
    id_error, name_error, group_error, secret_err = (errors.get(k) for k in ("id", "name", "group", "secret"))
    general = Card(
        ErrorSummary(summary) if summary else "",
        Div(
            Div(
                Label(
                    "Id", Span("*", cls="req", aria_hidden="true") if creating else "", fr="f-id", cls="label"
                ),
                Input(
                    type="text",
                    name="id",
                    id="f-id",
                    value=values.id,
                    cls="input mono-input",
                    readonly=not creating,
                    required=creating,
                    maxlength="64",
                    autocomplete="off",
                    spellcheck="false",
                    placeholder="console",
                    **_described("f-id", hint=True, error=bool(id_error)),
                ),
                P(
                    "Lowercase letters, digits, - and _. Bindings refer to it."
                    if creating
                    else "Fixed once created: bindings refer to it.",
                    cls="hint",
                    id="f-id-hint",
                ),
                _field_error(errors, "id", "f-id"),
                cls="field" + (" has-error" if id_error else ""),
            ),
            Div(
                Label("Name", Span("*", cls="req", aria_hidden="true"), fr="f-name", cls="label"),
                Input(
                    type="text",
                    name="name",
                    id="f-name",
                    value=values.name,
                    cls="input",
                    required=True,
                    maxlength="80",
                    autocomplete="off",
                    placeholder="Audio console",
                    data_slug_source="#f-id" if creating else None,
                    **_described("f-name", hint=False, error=bool(name_error)),
                ),
                _field_error(errors, "name", "f-name"),
                cls="field" + (" has-error" if name_error else ""),
            ),
            Div(
                Label("Status chip", fr="f-group", cls="label"),
                Input(
                    type="text",
                    name="group",
                    id="f-group",
                    value=values.group,
                    cls="input",
                    maxlength="80",
                    list="device-groups",
                    autocomplete="off",
                    placeholder="Lights, Sound…",
                    **_described("f-group", hint=True, error=bool(group_error)),
                ),
                P(
                    "Kiosk headers show one status chip per group. Empty = no chip.",
                    cls="hint",
                    id="f-group-hint",
                ),
                _field_error(errors, "group", "f-group"),
                cls="field",
            ),
            Div(
                Switch("enabled", label="Enabled", checked=values.enabled, id="f-enabled", show_state=True),
                P("A disabled device is not started; its controls cannot send.", cls="hint"),
                cls="field field-switch",
            ),
            cls="form-grid",
        ),
        _driver_choices(kinds, values.driver, url=url),
        title="Device",
        cls="device-general",
    )
    primary = [s for s in specs if s.primary]
    advanced = [s for s in specs if not s.primary]
    open_advanced = any(s.name in config_errors for s in advanced)
    connection = Card(
        Div(
            *(_config_field(s, values.config.get(s.name), config_errors, others) for s in primary),
            cls="form-grid",
        )
        if primary
        else P("This driver has no connection settings.", cls="hint"),
        Details(
            Summary(
                Icon("chevron-right"),
                Span(f"Advanced timing and tuning ({len(advanced)})"),
                cls="adv-summary",
            ),
            Div(
                *(_config_field(s, values.config.get(s.name), config_errors, others) for s in advanced),
                cls="form-grid",
            ),
            cls="adv-details",
            open=open_advanced,
        )
        if advanced
        else "",
        title="Connection",
        sub=DRIVER_INFO.get(values.driver, (values.driver,))[0],
        cls="device-connection",
    )
    show_secret = (
        values.driver in SECRET_DRIVERS
        or values.driver not in DRIVER_INFO
        or bool(values.secret)
        or bool(secret_err)
    )
    secret_status: Any = ""
    if values.secret and secret_found is not None and not secret_err:
        secret_status = (
            Span(Icon("check-circle"), "Found", cls="pill pill-ok")
            if secret_found
            else Span(Icon("alert-triangle"), "Not found on this server", cls="pill pill-warn")
        )
    secret = Card(
        Div(
            Label("Secret reference", fr="f-secret", cls="label"),
            Div(
                Input(
                    type="text",
                    name="secret",
                    id="f-secret",
                    value="" if secret_err else values.secret,
                    cls="input mono-input",
                    autocomplete="off",
                    spellcheck="false",
                    placeholder="file:qlc_web_password",
                    **_described("f-secret", hint=True, error=bool(secret_err)),
                ),
                secret_status,
                cls="secret-row",
            ),
            P(REFERENCE_HELP, cls="hint", id="f-secret-hint"),
            _field_error(errors, "secret", "f-secret"),
            cls="field" + (" has-error" if secret_err else ""),
        ),
        title="Credentials",
        cls="device-secret",
    )
    if not show_secret:
        secret = ""
    blocked_note: Any = ""
    if blocked:
        blocked_note = Div(
            P(
                Icon("alert-triangle"),
                Span("Not saved: this change would break controls that use the device."),
                cls="blocked-title",
            ),
            IssueList(list(blocked)),
            P(
                "Fix the problems, or use “Save anyway”: the affected controls then show as “Needs setup”."
                if any(i.control_id for i in blocked)
                else "Fix the problems, or use “Save anyway”.",
                cls="hint",
            ),
            cls="blocked-note",
            role="alert",
        )
    footer = (
        Div(
            Span(
                Span(cls="dot", aria_hidden="true"), Span("Unsaved changes"), cls="save-state is-dirty-note"
            ),
            Span("Saving applies it: a driver whose connection settings changed restarts.", cls="save-hint"),
            Btn(
                "Save anyway",
                icon="alert-triangle",
                id=f"{FORM_ID}-force",
                cls="btn-danger-ghost js-save",
                hx_post=url,
                hx_vals='{"force": "1"}',
                hx_target=f"#{FORM_ID}",
                hx_swap="outerHTML",
                hx_sync=f"#{FORM_ID}:queue last",
            )
            if blocked
            else "",
            Btn(
                "Create device" if creating else "Save",
                variant="primary",
                type="submit",
                icon="plus" if creating else "save",
                cls="js-save",
            ),
            cls="save-bar",
        )
        if editable
        else ""
    )
    return Form(
        Fieldset(
            blocked_note, general, connection, secret, disabled=not editable, cls="plain-fieldset cfg-stack"
        ),
        Datalist(*(Option(value=g) for g in groups), id="device-groups"),
        footer,
        id=FORM_ID,
        cls="device-form" + (" is-dirty" if dirty else ""),
        hx_post=url,
        hx_target="this",
        hx_swap="outerHTML",
        hx_sync="this:queue last",
        hx_disabled_elt="find .js-save",
        hx_disinherit="*",
        data_dirty_track=True if editable else None,
    )
