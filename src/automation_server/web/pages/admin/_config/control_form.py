"""The control editor: basics, behaviour (params), scene options and bindings (architecture §6).

Like the layout editor, the editor is one ``<form>`` driven by a small server-side state machine: every
edit operation posts the whole form with an ``op`` and gets the re-rendered editor back.

- ``op``: ``refresh`` (kind, display law or a binding's device changed), ``add-opt``, ``rm-opt:<i>``,
  ``up-opt:<i>``, ``down-opt:<i>``, ``add-b`` / ``rm-b:<j>`` (control bindings), ``add-ob:<i>`` /
  ``rm-ob:<i>:<j>`` (bindings of option ``i``).
- Field names: ``id``, ``kind``, ``label``, ``icon``, ``display``, ``step`` (% of travel), ``hard_max``
  (in the display unit, with ``hard_max_law`` saying which unit the text was typed in), ``reassert_on``
  (repeated), ``settle_s`` (scene groups: the settle window in seconds, about the longest fade-out
  between looks), ``opt-count``, ``opt-<i>-key|label|icon|confirm``, ``opt-<i>-b-count``,
  ``opt-<i>-b-<j>-device|address|role|min|max|params``, ``b-count``, ``b-<j>-…``. ``params`` is a
  hidden JSON object that carries a binding's driver parameters through the editor unchanged.
- Nothing is silently dropped: a control with more options or bindings than the editor handles
  (:data:`MAX_OPTIONS`, :data:`MAX_BINDINGS`) is shown in full and refused on save with a message; the
  stored ``hard_max`` is kept when its shown value was not changed (no re-quantizing on every save).
- Binding rows carry a driver-aware address helper: a ``<datalist>`` of discovered points (x32 names,
  QLC+ functions; loaded lazily per device and kind), a hint with the address patterns the driver accepts
  and, for ``qlcplus.osc``, the QLC+ input channel of the typed path (``input_channel()``), refreshed as
  you type.

:func:`build_control` turns a draft into a :class:`~automation_server.core.model.Control`, writing field
errors onto the draft; the page then runs ``core.validate.validate_site`` on the candidate site and
:func:`attach_issues` shows the findings next to the option or binding they are about.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from fasthtml.common import (
    Button,
    Datalist,
    Dialog,
    Div,
    Fieldset,
    Form,
    Input,
    Label,
    Li,
    Ol,
    Option,
    P,
    Span,
)
from fasthtml.common import Select as SelectEl
from pydantic import ValidationError
from starlette.datastructures import FormData

from automation_server.core.issues import Issue, Severity
from automation_server.core.mapping import clamp01, x32_float_to_db
from automation_server.core.model import (
    CONTROL_ID_RE,
    DEFAULT_SETTLE_S,
    MAX_SETTLE_S,
    Binding,
    BindingRole,
    ConfirmMode,
    Control,
    ControlKind,
    ControlParams,
    Device,
    DisplayLaw,
)
from automation_server.core.model import (
    Option as OptionModel,
)
from automation_server.core.validate import ADDRESS_KIND
from automation_server.drivers.base import AddressKind
from automation_server.web.components.forms import ErrorItem, ErrorSummary
from automation_server.web.components.icons import ICON_NAMES, Icon, icon_href
from automation_server.web.components.primitives import Card
from automation_server.web.pages.admin._config.common import (
    KIND_LABELS,
    MINUS_INF,
    RESERVED_IDS,
    Notice,
    dom_id,
    parse_level,
    short_message,
    text_field,
)

__all__ = [
    "EDITOR_ID",
    "BindingDraft",
    "ControlDraft",
    "ControlEditor",
    "IconDialog",
    "OptionDraft",
    "address_hint_text",
    "apply_op",
    "attach_issues",
    "build_control",
    "draft_from_control",
    "draft_from_form",
    "hint_keys",
    "level_from_text",
    "starter_draft",
]

EDITOR_ID: Final = "control-editor"
MAX_OPTIONS: Final = 48
MAX_BINDINGS: Final = 64
"""Per list (the control's, or one option's)."""
PARSE_LIMIT: Final = 256
"""Rows read from one posted list at most (a sanity bound against oversized posts)."""
MAX_PARAMS_JSON: Final = 4000
ROLE_LABELS: Final[Mapping[BindingRole, str]] = {
    BindingRole.BOTH: "Send + read",
    BindingRole.COMMAND: "Send only",
    BindingRole.FEEDBACK: "Read only",
}


# --------------------------------------------------------------------------- drafts
@dataclass(slots=True)
class BindingDraft:
    device: str = ""
    address: str = ""
    role: str = BindingRole.BOTH.value
    min: str = "0"
    max: str = "1"
    params: dict[str, Any] = field(default_factory=dict)
    """Driver parameters of the stored binding (not edited here; carried through)."""
    errors: dict[str, str] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)


@dataclass(slots=True)
class OptionDraft:
    key: str = ""
    label: str = ""
    icon: str = ""
    confirm: str = ConfirmMode.NONE.value
    bindings: list[BindingDraft] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)


@dataclass(slots=True)
class ControlDraft:
    id: str = ""
    kind: str = ControlKind.LEVEL.value
    label: str = ""
    icon: str = ""
    display: str = DisplayLaw.PERCENT.value
    step: str = "1"
    hard_max: str = ""
    reassert_on: list[str] = field(default_factory=list)
    settle: str = ""
    """Scene groups: ``params.settle_s`` in seconds ('' = the default)."""
    options: list[OptionDraft] = field(default_factory=list)
    bindings: list[BindingDraft] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)
    overflow: list[str] = field(default_factory=list)
    """Lists longer than the editor handles: shown, and saving is refused (never truncated)."""
    notice: str | None = None
    """Why an edit operation was not done (e.g. "add" at the limit)."""

    @property
    def control_kind(self) -> ControlKind:
        try:
            return ControlKind(self.kind)
        except ValueError:
            return ControlKind.LEVEL

    @property
    def law(self) -> DisplayLaw:
        try:
            return DisplayLaw(self.display)
        except ValueError:
            return DisplayLaw.PERCENT

    def error_count(self) -> int:
        count = len(self.errors)
        for option in self.options:
            count += len(option.errors) + sum(len(b.errors) for b in option.bindings)
        return count + sum(len(b.errors) for b in self.bindings)


def _num(value: float) -> str:
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _level_text(level: float, law: DisplayLaw) -> str:
    """A 0..1 level in display units ('' for 1.0 = no cap)."""
    if level >= 1.0:
        return ""
    if law is DisplayLaw.X32_DB:
        db = x32_float_to_db(level)
        return MINUS_INF if db == -math.inf else _num(round(db, 1))
    return _num(round(clamp01(level) * 100.0, 2))


def level_from_text(text: str, law: DisplayLaw) -> float:
    """A level typed in display units (dB or %) → 0..1 (raises ``ValueError`` with a readable message)."""
    return _level_from_text(text, law)


def starter_draft(kind: str, devices: Sequence[Device]) -> ControlDraft:
    """A new control's draft: one empty binding (or one option with one), on the only device if there is
    exactly one."""
    draft = ControlDraft(kind=kind if kind in {k.value for k in ControlKind} else ControlKind.LEVEL.value)
    device = devices[0].id if len(devices) == 1 else ""
    if draft.control_kind is ControlKind.SCENE_GROUP:
        draft.options = [OptionDraft(bindings=[BindingDraft(device=device)])]
    else:
        draft.bindings = [BindingDraft(device=device)]
    if draft.control_kind is ControlKind.LEVEL:
        draft.display = DisplayLaw.PERCENT.value
    return draft


def _level_from_text(text: str, law: DisplayLaw) -> float:
    return parse_level(text, law)


def _binding_draft(b: Binding) -> BindingDraft:
    return BindingDraft(
        device=b.device,
        address=b.address,
        role=b.role.value,
        min=_num(b.min),
        max=_num(b.max),
        params=dict(b.params),
    )


def draft_from_control(control: Control) -> ControlDraft:
    params = control.params
    return ControlDraft(
        id=control.id,
        kind=control.kind.value,
        label=control.label,
        icon=control.icon or "",
        display=params.display.value,
        step=_num(round(params.step * 100.0, 4)),
        hard_max=_level_text(params.hard_max, params.display),
        reassert_on=list(params.reassert_on),
        settle="" if params.settle_s == DEFAULT_SETTLE_S else _num(params.settle_s),
        options=[
            OptionDraft(
                key=o.key,
                label=o.label,
                icon=o.icon or "",
                confirm=o.confirm.value,
                bindings=[_binding_draft(b) for b in o.bindings],
            )
            for o in control.options
        ],
        bindings=[_binding_draft(b) for b in control.bindings],
    )


def _count(form: FormData, name: str) -> int:
    try:
        return max(0, min(int(text_field(form, name) or 0), PARSE_LIMIT))
    except ValueError:
        return 0


def _params(form: FormData, name: str) -> dict[str, Any]:
    raw = form.get(name)
    if not isinstance(raw, str) or not raw or len(raw) > MAX_PARAMS_JSON:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _bindings_from_form(form: FormData, prefix: str, overflow: list[str], where: str) -> list[BindingDraft]:
    rows = []
    count = _count(form, f"{prefix}count")
    if count > MAX_BINDINGS:
        overflow.append(f"{where} has {count} bindings; the editor handles at most {MAX_BINDINGS}.")
    for j in range(count):
        p = f"{prefix}{j}-"
        rows.append(
            BindingDraft(
                device=text_field(form, f"{p}device", max_len=64),
                address=text_field(form, f"{p}address", max_len=256),
                role=text_field(form, f"{p}role", max_len=16) or BindingRole.BOTH.value,
                min=text_field(form, f"{p}min", max_len=16) or "0",
                max=text_field(form, f"{p}max", max_len=16) or "1",
                params=_params(form, f"{p}params"),
            )
        )
    return rows


def draft_from_form(form: FormData, *, fixed_id: str | None = None) -> ControlDraft:
    """The draft as typed (no validation). ``fixed_id`` overrides the id field (edit pages)."""
    draft = ControlDraft(
        id=fixed_id if fixed_id is not None else text_field(form, "id", max_len=80),
        kind=text_field(form, "kind", max_len=20) or ControlKind.LEVEL.value,
        label=text_field(form, "label", max_len=120),
        icon=text_field(form, "icon", max_len=48),
        display=text_field(form, "display", max_len=16) or DisplayLaw.PERCENT.value,
        step=text_field(form, "step", max_len=16),
        hard_max=text_field(form, "hard_max", max_len=16),
        reassert_on=[v for v in form.getlist("reassert_on") if isinstance(v, str)][:32],
        settle=text_field(form, "settle_s", max_len=16),
    )
    draft.bindings = _bindings_from_form(form, "b-", draft.overflow, "This control")
    typed_law = text_field(form, "hard_max_law", max_len=16)
    if draft.hard_max and typed_law and typed_law != draft.law.value:
        try:  # the display law changed: keep the same cap, shown in the new unit
            level = _level_from_text(draft.hard_max, DisplayLaw(typed_law))
            draft.hard_max = _level_text(level, draft.law)
        except ValueError:
            pass
    count = _count(form, "opt-count")
    if count > MAX_OPTIONS:
        draft.overflow.append(f"This control has {count} options; the editor handles at most {MAX_OPTIONS}.")
    for i in range(count):
        p = f"opt-{i}-"
        key = text_field(form, f"{p}key", max_len=40)
        draft.options.append(
            OptionDraft(
                key=key,
                label=text_field(form, f"{p}label", max_len=120),
                icon=text_field(form, f"{p}icon", max_len=48),
                confirm=text_field(form, f"{p}confirm", max_len=8) or ConfirmMode.NONE.value,
                bindings=_bindings_from_form(form, f"{p}b-", draft.overflow, f"Option “{key or i + 1}”"),
            )
        )
    return draft


def apply_op(draft: ControlDraft, op: str, devices: Sequence[Device]) -> str | None:
    """Apply one edit operation in place; returns the id of the element to focus."""
    parts = op.split(":")
    action = parts[0]
    nums: list[int] = []
    for part in parts[1:]:
        try:
            nums.append(int(part))
        except ValueError:
            return None
    default_device = devices[0].id if len(devices) == 1 else ""
    if action == "add-opt":
        if len(draft.options) >= MAX_OPTIONS:
            draft.notice = f"A scene group holds at most {MAX_OPTIONS} options."
            return "add-opt"
        draft.options.append(OptionDraft(bindings=[BindingDraft(device=default_device)]))
        return f"opt-{len(draft.options) - 1}-key"
    if action == "add-b":
        if len(draft.bindings) >= MAX_BINDINGS:
            draft.notice = f"A control holds at most {MAX_BINDINGS} bindings."
            return "add-b"
        draft.bindings.append(BindingDraft(device=default_device))
        return f"b-{len(draft.bindings) - 1}-device"
    if action == "rm-b" and nums and 0 <= nums[0] < len(draft.bindings):
        draft.bindings.pop(nums[0])
        return "add-b"
    if not nums or not 0 <= nums[0] < len(draft.options):
        return None
    i = nums[0]
    options = draft.options
    if action == "rm-opt":
        options.pop(i)
        return "add-opt"
    if action == "up-opt" and i > 0:
        options[i - 1], options[i] = options[i], options[i - 1]
        return f"opt-{i - 1}-up" if i - 1 > 0 else f"opt-{i - 1}-down"
    if action == "down-opt" and i < len(options) - 1:
        options[i + 1], options[i] = options[i], options[i + 1]
        return f"opt-{i + 1}-down" if i + 1 < len(options) - 1 else f"opt-{i + 1}-up"
    if action == "add-ob":
        if len(options[i].bindings) >= MAX_BINDINGS:
            draft.notice = f"An option holds at most {MAX_BINDINGS} bindings."
            return f"add-ob-{i}"
        options[i].bindings.append(BindingDraft(device=default_device))
        return f"opt-{i}-b-{len(options[i].bindings) - 1}-device"
    if action == "rm-ob" and len(nums) > 1 and 0 <= nums[1] < len(options[i].bindings):
        options[i].bindings.pop(nums[1])
        return f"add-ob-{i}"
    return None


# --------------------------------------------------------------------------- building
def _messages(exc: ValidationError) -> dict[str, str]:
    found: dict[str, str] = {}
    for err in exc.errors(include_url=False, include_input=False):
        loc = str(err["loc"][0]) if err["loc"] else "__root__"
        message = str(err["msg"]).removeprefix("Value error, ")
        found.setdefault(loc, message[:1].upper() + message[1:])
    return found


def _float(text: str) -> float | None:
    try:
        value = float(text.replace(",", "."))
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _build_binding(row: BindingDraft, devices: Mapping[str, Device], *, level: bool) -> Binding | None:
    row.errors = {}
    if not row.device:
        row.errors["device"] = "Pick a device"
    elif row.device not in devices:
        row.errors["device"] = "This device no longer exists"
    if not row.address:
        row.errors["address"] = "Enter an address"
    lo, hi = (_float(row.min), _float(row.max)) if level else (0.0, 1.0)
    if lo is None:
        row.errors["min"] = "Enter 0–1"
    if hi is None:
        row.errors["max"] = "Enter 0–1"
    if row.errors:
        return None
    try:
        return Binding(
            device=row.device,
            address=row.address,
            role=BindingRole(row.role),
            min=lo,
            max=hi,
            params=row.params,
        )
    except ValueError as exc:
        found = _messages(exc) if isinstance(exc, ValidationError) else {"role": "Pick a role"}
        for key, message in found.items():
            row.errors[key if key in ("address", "role", "min", "max") else "max"] = message
        return None


def build_control(
    draft: ControlDraft,
    devices: Mapping[str, Device],
    *,
    creating: bool,
    existing: Control | None = None,
) -> Control | None:
    """The control the draft describes, or None (field errors are written onto the draft).

    ``existing`` (the stored control) keeps an exact ``hard_max`` whose shown value was not changed."""
    draft.errors = {}
    if draft.overflow:
        draft.errors["overflow"] = " ".join(draft.overflow) + " Not saved: edit it in the seed file instead."
    kind = draft.control_kind
    if draft.kind not in {k.value for k in ControlKind}:
        draft.errors["kind"] = "Pick a kind"
    if creating:
        if not draft.id:
            draft.errors["id"] = "Enter an id"
        elif len(draft.id) > 64 or not CONTROL_ID_RE.fullmatch(draft.id):
            draft.errors["id"] = "Lowercase dotted id, e.g. hall.volume (letters, digits, - and _)"
        elif draft.id in RESERVED_IDS:
            draft.errors["id"] = f"“{draft.id}” is reserved; pick another"
    if not draft.label:
        draft.errors["label"] = "Enter a label"
    elif len(draft.label) > 80:
        draft.errors["label"] = "At most 80 characters"
    if draft.icon and draft.icon not in ICON_NAMES:
        draft.errors["icon"] = "Pick an icon from the list"
    params: dict[str, Any] = {}
    if kind is ControlKind.LEVEL:
        params["display"] = draft.law
        step = _float(draft.step) if draft.step else 1.0
        if step is None or not 0 < step <= 100:
            draft.errors["step"] = "Enter 0.01–100 %"
        else:
            params["step"] = step / 100.0
        if draft.hard_max:
            try:
                hard_max = _level_from_text(draft.hard_max, draft.law)
            except ValueError as exc:
                draft.errors["hard_max"] = str(exc)
            else:
                if hard_max <= 0.0:
                    draft.errors["hard_max"] = (
                        "That locks the control at the bottom for everyone; leave it empty for the full range"
                    )
                elif (
                    existing is not None
                    and existing.kind is ControlKind.LEVEL
                    and _level_text(existing.params.hard_max, draft.law) == _level_text(hard_max, draft.law)
                ):
                    hard_max = existing.params.hard_max  # unchanged: keep the exact stored value
                params["hard_max"] = hard_max
    if kind is not ControlKind.SCENE_GROUP:
        unknown = [d for d in draft.reassert_on if d not in devices]
        if unknown:
            draft.errors["reassert_on"] = f"Unknown device: {', '.join(unknown)}"
        params["reassert_on"] = tuple(dict.fromkeys(d for d in draft.reassert_on if d in devices))
    elif draft.settle:
        settle = _float(draft.settle)
        if settle is None or not 0 <= settle <= MAX_SETTLE_S:
            draft.errors["settle_s"] = f"Enter 0–{MAX_SETTLE_S:g} seconds"
        else:
            params["settle_s"] = settle
    try:
        control_params = ControlParams(**params)
    except ValidationError as exc:
        for key, message in _messages(exc).items():
            known = ("step", "hard_max", "reassert_on", "settle_s")
            draft.errors[key if key in known else "hard_max"] = message
        control_params = ControlParams()
    options: list[OptionModel] = []
    bindings: list[Binding] = []
    if kind is ControlKind.SCENE_GROUP:
        for option in draft.options:
            option.errors = {}
            built = [_build_binding(b, devices, level=False) for b in option.bindings]
            if not option.key:
                option.errors["key"] = "Enter a key"
            if not option.label:
                option.errors["label"] = "Enter a label"
            if option.icon and option.icon not in ICON_NAMES:
                option.errors["icon"] = "Pick an icon from the list"
            if option.errors or any(b is None for b in built):
                continue
            try:
                options.append(
                    OptionModel(
                        key=option.key,
                        label=option.label,
                        icon=option.icon or None,
                        confirm=ConfirmMode(option.confirm),
                        bindings=tuple(b for b in built if b is not None),
                    )
                )
            except ValueError as exc:
                found = _messages(exc) if isinstance(exc, ValidationError) else {"confirm": "Pick a mode"}
                for key, message in found.items():
                    option.errors[key if key in ("key", "label", "icon", "confirm") else "key"] = message
        keys = [o.key for o in draft.options if o.key]
        for option in draft.options:
            if option.key and keys.count(option.key) > 1:
                option.errors.setdefault("key", "Each option needs its own key")
    else:
        built = [_build_binding(b, devices, level=kind is ControlKind.LEVEL) for b in draft.bindings]
        bindings = [b for b in built if b is not None]
    if draft.error_count():
        return None
    try:
        return Control(
            id=draft.id,
            kind=kind,
            label=draft.label,
            icon=draft.icon or None,
            params=control_params,
            options=tuple(options),
            bindings=tuple(bindings),
        )
    except ValidationError as exc:
        for key, message in _messages(exc).items():
            draft.errors[key if key in ("id", "label", "icon", "kind") else "id"] = message
        return None


def attach_issues(draft: ControlDraft, issues: Iterable[Issue]) -> list[Issue]:
    """Put each issue about this control next to its option/binding; returns the ones left over."""
    leftover: list[Issue] = []
    for issue in issues:
        if issue.control_id != draft.id:
            leftover.append(issue)
            continue
        target_bindings = draft.bindings
        holder: Any = draft
        if issue.option_key is not None:
            option = next((o for o in draft.options if o.key == issue.option_key), None)
            if option is None:
                draft.issues.append(issue)
                continue
            holder, target_bindings = option, option.bindings
        if issue.address is not None:
            row = next(
                (b for b in target_bindings if b.address == issue.address and b.device == issue.device_id),
                None,
            )
            if row is not None:
                row.issues.append(issue)
                continue
        holder.issues.append(issue)
    return leftover


# --------------------------------------------------------------------------- address helper
def address_hint_text(
    driver_kind: str | None, kind: AddressKind, address: str, driver: Any = None, *, registry: Any = None
) -> str:
    """The helper line under an address field, from the driver itself (``Driver.address_hint``: patterns,
    the QLC+ input channel of an OSC path…). ``driver`` is the running driver; without one (disabled,
    misconfigured) ``registry`` gives its class by kind. A driver without hints gives ""."""
    if driver_kind is None:
        return "Pick a device first."
    source = driver
    if source is None and registry is not None:
        try:
            source = registry.get(driver_kind)
        except Exception:
            return ""
    hint = getattr(source, "address_hint", None)
    if not callable(hint):
        return ""
    try:
        return str(hint(kind, address))
    except Exception:
        return ""


# --------------------------------------------------------------------------- rendering
def _err(errors: Mapping[str, str], key: str, field_id: str) -> Any:
    message = errors.get(key)
    if not message:
        return ""
    return P(Icon("alert-circle"), Span(message), cls="field-error", id=f"{field_id}-error")


def _aria(errors: Mapping[str, str], key: str, field_id: str, hint: bool = False) -> dict[str, Any]:
    described = [f"{field_id}-hint"] if hint else []
    if key in errors:
        described.append(f"{field_id}-error")
    return {
        "aria_invalid": "true" if key in errors else None,
        "aria_describedby": " ".join(described) or None,
    }


def _issue_lines(issues: Sequence[Issue]) -> Any:
    if not issues:
        return ""
    return Div(
        *(
            P(
                Icon("x-circle" if i.severity is Severity.ERROR else "alert-triangle"),
                Span(short_message(i)),
                cls=f"inline-issue is-{i.severity.value}",
            )
            for i in issues
        ),
        cls="inline-issues",
    )


def _op_button(
    icon: str,
    label: str,
    op: str,
    *,
    url: str,
    element_id: str,
    focus: str | None,
    disabled: bool = False,
    danger: bool = False,
) -> Any:
    return Button(
        Icon(icon),
        type="button",
        cls="icon-btn tool-btn" + (" is-danger" if danger else ""),
        id=element_id,
        aria_label=label,
        title=label,
        disabled=disabled,
        hx_post=url,
        hx_vals=f'{{"op": "{op}"}}',
        hx_target=f"#{EDITOR_ID}",
        hx_swap="outerHTML",
        hx_sync=f"#{EDITOR_ID}:queue last",
        autofocus=element_id == focus,
    )


def _select(name: str, options: Sequence[tuple[str, str]], value: str, *, field_id: str, **attrs: Any) -> Any:
    return Div(
        SelectEl(
            *(Option(text, value=val, selected=val == value) for val, text in options),
            name=name,
            id=field_id,
            cls="input",
            **attrs,
        ),
        Icon("chevron-down", cls="icon select-chevron"),
        cls="select-wrap",
    )


def IconField(name: str, value: str, *, field_id: str, label: str = "Icon", error: str | None = None) -> Any:
    """Hidden input + a button that opens the shared icon dialog (``admin-config.js``)."""
    shown = value or "circle-dashed"
    return Div(
        Span(label, cls="label", id=f"{field_id}-label"),
        Input(type="hidden", name=name, id=field_id, value=value),
        Button(
            Span(Icon(shown), cls="icon-preview", data_icon_preview=True),
            Span(value or "No icon", cls="icon-name", data_icon_name=True),
            Icon("chevron-down"),
            type="button",
            cls="input icon-pick",
            data_icon_open=field_id,
            aria_haspopup="dialog",
            aria_labelledby=f"{field_id}-label {field_id}-btn",
            id=f"{field_id}-btn",
        ),
        P(Icon("alert-circle"), Span(error), cls="field-error") if error else "",
        cls="field icon-field",
    )


def IconDialog() -> Any:
    """The one icon picker of a page: a searchable grid of every sprite symbol."""
    names = sorted(ICON_NAMES)
    return Dialog(
        Div(
            Div(
                Span(Icon("palette"), cls="dialog-icon", aria_hidden="true"),
                Div(Span("Choose an icon", cls="dialog-title", id="icon-dialog-title"), cls="dialog-titles"),
                Form(
                    Button(Icon("x"), type="submit", cls="icon-btn", aria_label="Close"),
                    method="dialog",
                    cls="dialog-close",
                ),
                cls="dialog-head",
            ),
            Div(
                Input(
                    type="search",
                    cls="input",
                    placeholder="Filter icons…",
                    aria_label="Filter icons",
                    data_icon_filter=True,
                    autocomplete="off",
                ),
                Div(
                    Button(
                        Icon("circle-dashed"),
                        Span("None"),
                        type="button",
                        cls="icon-choice",
                        data_icon_value="",
                        title="No icon",
                    ),
                    *(
                        Button(Icon(n), Span(n), type="button", cls="icon-choice", data_icon_value=n, title=n)
                        for n in names
                    ),
                    cls="icon-grid",
                    role="list",
                ),
                cls="dialog-body",
            ),
            cls="icon-dialog-inner",
        ),
        id="icon-dialog",
        cls="dialog icon-dialog",
        aria_labelledby="icon-dialog-title",
        data_sprite=icon_href("sun").split("#", 1)[0],
    )


def _device_options(devices: Sequence[Device], value: str) -> list[tuple[str, str]]:
    options = [("", "Choose a device…")]
    names = [d.name.casefold() for d in devices]
    for d in devices:
        name = d.name if names.count(d.name.casefold()) == 1 else f"{d.name} · {d.id}"
        options.append((d.id, name + ("" if d.enabled else " (disabled)")))
    if value and all(d.id != value for d in devices):
        options.append((value, f"{value} (missing)"))
    return options


def _binding_row(
    row: BindingDraft,
    prefix: str,
    *,
    kind: ControlKind,
    devices: Sequence[Device],
    by_id: Mapping[str, Device],
    url: str,
    editable: bool,
    focus: str | None,
    remove_op: str,
    datalists: set[tuple[str, str]],
    hint: str,
) -> Any:
    device = by_id.get(row.device)
    address_kind = ADDRESS_KIND[kind]
    dev_id, addr_id, role_id = f"{prefix}device", f"{prefix}address", f"{prefix}role"
    min_id, max_id = f"{prefix}min", f"{prefix}max"
    list_id = None
    if device is not None and editable:
        list_id = f"dl-{dom_id(device.id)}-{address_kind.value}"
        datalists.add((device.id, address_kind.value))
    hint_id = f"{addr_id}-hint"
    address_attrs: dict[str, Any] = {}
    if device is not None and editable and device.driver == "qlcplus.osc":
        address_attrs = {
            "hx_get": f"/admin/devices/{device.id}/address-hint?kind={address_kind.value}&field={addr_id}",
            "hx_trigger": "input changed delay:250ms",
            "hx_target": f"#{hint_id}",
            "hx_swap": "outerHTML",
            "hx_sync": "this:replace",
        }
    level = kind is ControlKind.LEVEL
    roles = [(r.value, ROLE_LABELS[r]) for r in BindingRole]
    return Li(
        Div(
            Div(
                Label("Device", fr=dev_id, cls="label"),
                _select(
                    dev_id,
                    _device_options(devices, row.device),
                    row.device,
                    field_id=dev_id,
                    hx_post=url,
                    hx_trigger="change",
                    hx_vals='{"op": "refresh"}',
                    hx_target=f"#{EDITOR_ID}",
                    hx_swap="outerHTML",
                    hx_sync=f"#{EDITOR_ID}:queue last",
                    autofocus=dev_id == focus,
                    **_aria(row.errors, "device", dev_id),
                ),
                _err(row.errors, "device", dev_id),
                cls="field b-device",
            ),
            Div(
                Label("Address", fr=addr_id, cls="label"),
                Input(
                    type="text",
                    name=addr_id,
                    id=addr_id,
                    value=row.address,
                    cls="input mono-input",
                    list=list_id,
                    autocomplete="off",
                    spellcheck="false",
                    placeholder="/path, function:Name, scene:1…",
                    **address_attrs,
                    **_aria(row.errors, "address", addr_id, hint=True),
                ),
                P(hint, id=hint_id, cls="hint addr-hint"),
                _err(row.errors, "address", addr_id),
                cls="field b-address",
            ),
            Div(
                Label("Role", fr=role_id, cls="label"),
                _select(role_id, roles, row.role, field_id=role_id, **_aria(row.errors, "role", role_id)),
                _err(row.errors, "role", role_id),
                cls="field b-role",
            ),
            Div(
                Label("Range", fr=min_id, cls="label"),
                Div(
                    Input(
                        type="text",
                        inputmode="decimal",
                        name=min_id,
                        id=min_id,
                        value=row.min,
                        cls="input tnum",
                        aria_label="Minimum (0–1)",
                        **_aria(row.errors, "min", min_id),
                    ),
                    Span("–", cls="range-sep", aria_hidden="true"),
                    Input(
                        type="text",
                        inputmode="decimal",
                        name=max_id,
                        id=max_id,
                        value=row.max,
                        cls="input tnum",
                        aria_label="Maximum (0–1)",
                        **_aria(row.errors, "max", max_id),
                    ),
                    cls="range-pair",
                ),
                _err(row.errors, "min", min_id) or _err(row.errors, "max", max_id),
                cls="field b-range",
            )
            if level
            else Div(
                Input(type="hidden", name=min_id, value=row.min),
                Input(type="hidden", name=max_id, value=row.max),
                cls="b-hidden",
            ),
            Input(type="hidden", name=f"{prefix}params", value=json.dumps(row.params)) if row.params else "",
            Div(
                _op_button(
                    "trash-2",
                    "Remove binding",
                    remove_op,
                    url=url,
                    element_id=f"{prefix}remove",
                    focus=focus,
                    danger=True,
                )
                if editable
                else "",
                cls="b-tools",
            ),
            cls="binding-grid" + (" is-level" if level else ""),
        ),
        _issue_lines(row.issues),
        cls="binding-row" + (" has-error" if row.errors else ""),
    )


def _bindings_block(
    rows: Sequence[BindingDraft],
    prefix: str,
    *,
    kind: ControlKind,
    devices: Sequence[Device],
    url: str,
    editable: bool,
    focus: str | None,
    add_op: str,
    add_id: str,
    remove_op: str,
    datalists: set[tuple[str, str]],
    hints: Mapping[str, str],
) -> Any:
    by_id = {d.id: d for d in devices}
    items = [
        _binding_row(
            row,
            f"{prefix}{j}-",
            kind=kind,
            devices=devices,
            by_id=by_id,
            url=url,
            editable=editable,
            focus=focus,
            remove_op=f"{remove_op}:{j}",
            datalists=datalists,
            hint=hints.get(f"{prefix}{j}-", ""),
        )
        for j, row in enumerate(rows)
    ]
    return Div(
        Ol(*items, cls="binding-list", role="list")
        if items
        else P("No bindings yet: add one to connect this to a device.", cls="layout-empty"),
        Input(type="hidden", name=f"{prefix}count", value=str(len(rows))),
        Button(
            Icon("plus"),
            Span("Add binding"),
            type="button",
            cls="btn btn-ghost btn-sm add-row",
            id=add_id,
            hx_post=url,
            hx_vals=f'{{"op": "{add_op}"}}',
            hx_target=f"#{EDITOR_ID}",
            hx_swap="outerHTML",
            hx_sync=f"#{EDITOR_ID}:queue last",
            autofocus=add_id == focus,
        )
        if editable
        else "",
        cls="bindings-block",
    )


def _option_card(
    option: OptionDraft,
    i: int,
    *,
    count: int,
    devices: Sequence[Device],
    url: str,
    editable: bool,
    focus: str | None,
    datalists: set[tuple[str, str]],
    hints: Mapping[str, str],
) -> Any:
    p = f"opt-{i}-"
    key_id, label_id, confirm_name = f"{p}key", f"{p}label", f"{p}confirm"
    confirm = Div(
        Span("Confirm", cls="label", id=f"{p}confirm-label"),
        Div(
            *(
                Label(
                    Input(
                        type="radio",
                        name=confirm_name,
                        value=mode.value,
                        checked=option.confirm == mode.value,
                        cls="seg-radio",
                    ),
                    Span(word),
                    cls="seg-btn",
                )
                for mode, word in ((ConfirmMode.NONE, "Tap"), (ConfirmMode.HOLD, "Hold"))
            ),
            cls="seg seg-sm seg-radios",
            role="radiogroup",
            aria_labelledby=f"{p}confirm-label",
        ),
        cls="field opt-confirm",
    )
    tools = (
        Div(
            _op_button(
                "chevron-up",
                "Move option up",
                f"up-opt:{i}",
                url=url,
                element_id=f"{p}up",
                focus=focus,
                disabled=i == 0,
            ),
            _op_button(
                "chevron-down",
                "Move option down",
                f"down-opt:{i}",
                url=url,
                element_id=f"{p}down",
                focus=focus,
                disabled=i == count - 1,
            ),
            _op_button(
                "trash-2",
                "Remove option",
                f"rm-opt:{i}",
                url=url,
                element_id=f"{p}remove",
                focus=focus,
                danger=True,
            ),
            cls="opt-tools",
        )
        if editable
        else ""
    )
    return Li(
        Div(
            Span(str(i + 1), cls="place-pos tnum", aria_hidden="true"),
            IconField(f"{p}icon", option.icon, field_id=f"{p}icon", error=option.errors.get("icon")),
            Div(
                Label("Key", fr=key_id, cls="label"),
                Input(
                    type="text",
                    name=key_id,
                    id=key_id,
                    value=option.key,
                    cls="input mono-input",
                    maxlength="32",
                    autocomplete="off",
                    spellcheck="false",
                    placeholder="full",
                    autofocus=key_id == focus,
                    **_aria(option.errors, "key", key_id),
                ),
                _err(option.errors, "key", key_id),
                cls="field opt-key",
            ),
            Div(
                Label("Label", fr=label_id, cls="label"),
                Input(
                    type="text",
                    name=label_id,
                    id=label_id,
                    value=option.label,
                    cls="input",
                    maxlength="80",
                    autocomplete="off",
                    placeholder="Full",
                    **_aria(option.errors, "label", label_id),
                ),
                _err(option.errors, "label", label_id),
                cls="field opt-label",
            ),
            confirm,
            tools,
            cls="opt-head",
        ),
        _issue_lines(option.issues),
        _bindings_block(
            option.bindings,
            f"{p}b-",
            kind=ControlKind.SCENE_GROUP,
            devices=devices,
            url=url,
            editable=editable,
            focus=focus,
            add_op=f"add-ob:{i}",
            add_id=f"add-ob-{i}",
            remove_op=f"rm-ob:{i}",
            datalists=datalists,
            hints=hints,
        ),
        cls="opt-card" + (" has-error" if option.errors else ""),
    )


_ERROR_TARGETS: Final[Mapping[str, str]] = {
    "id": "f-id",
    "label": "f-label",
    "icon": "f-icon-btn",
    "kind": f"f-kind-{next(iter(KIND_LABELS)).value}",
    "step": "f-step",
    "hard_max": "f-hard_max",
    "settle_s": "f-settle_s",
}
"""Error key -> the field its error-summary entry links to (``reassert_on``, ``overflow``: none)."""


def _kind_field(draft: ControlDraft, *, url: str, editable: bool) -> Any:
    cards = []
    for kind, (word, _plural, text) in KIND_LABELS.items():
        cards.append(
            Label(
                Input(
                    type="radio",
                    name="kind",
                    value=kind.value,
                    id=f"f-kind-{kind.value}",  # an id lets htmx put focus back after the refresh swap
                    checked=draft.kind == kind.value,
                    cls="choice-input",
                    hx_post=url,
                    hx_trigger="change",
                    hx_vals='{"op": "refresh"}',
                    hx_target=f"#{EDITOR_ID}",
                    hx_swap="outerHTML",
                    hx_sync=f"#{EDITOR_ID}:queue last",
                ),
                Span(Span(word, cls="choice-title"), Span(text, cls="choice-desc"), cls="choice-text"),
                cls="choice",
            )
        )
    return Div(
        Span("Kind", cls="label", id="kind-label"),
        Div(*cards, cls="choices choices-3", role="radiogroup", aria_labelledby="kind-label"),
        _err(draft.errors, "kind", "kind"),
        cls="field kind-field",
    )


def _behaviour_card(draft: ControlDraft, devices: Sequence[Device], *, url: str) -> Any:
    kind = draft.control_kind
    law = draft.law
    hidden = [Input(type="hidden", name="hard_max_law", value=law.value)]
    if kind is ControlKind.SCENE_GROUP:
        settle = Div(
            Label("Settle time", fr="f-settle_s", cls="label"),
            Div(
                Input(
                    type="text",
                    inputmode="decimal",
                    name="settle_s",
                    id="f-settle_s",
                    value=draft.settle,
                    cls="input tnum",
                    placeholder=_num(DEFAULT_SETTLE_S),
                    **_aria(draft.errors, "settle_s", "f-settle_s", hint=True),
                ),
                Span("s", cls="input-suffix", aria_hidden="true"),
                cls="input-group",
            ),
            P(
                "About the longest fade-out between looks. Looks that still run side by side after a look "
                "change are a crossfade for this long; after it, panels say “Previous look still running”. "
                "0 = report it at once.",
                cls="hint",
                id="f-settle_s-hint",
            ),
            _err(draft.errors, "settle_s", "f-settle_s"),
            cls="field",
        )
        return Card(
            *hidden,
            Input(type="hidden", name="display", value=draft.display),
            Input(type="hidden", name="step", value=draft.step),
            Input(type="hidden", name="hard_max", value=draft.hard_max),
            *(Input(type="hidden", name="reassert_on", value=d) for d in draft.reassert_on),
            Div(settle, cls="form-grid behaviour-grid"),
            title="Behaviour",
            cls="behaviour-card",
        )
    fields: list[Any] = []
    if kind is ControlKind.LEVEL:
        display = Div(
            Span("Readout", cls="label", id="display-label"),
            Div(
                *(
                    Label(
                        Input(
                            type="radio",
                            name="display",
                            value=value.value,
                            id=f"f-display-{value.value}",
                            checked=law is value,
                            cls="seg-radio",
                            hx_post=url,
                            hx_trigger="change",
                            hx_vals='{"op": "refresh"}',
                            hx_target=f"#{EDITOR_ID}",
                            hx_swap="outerHTML",
                            hx_sync=f"#{EDITOR_ID}:queue last",
                        ),
                        Span(word),
                        cls="seg-btn",
                    )
                    for value, word in ((DisplayLaw.PERCENT, "Percent"), (DisplayLaw.X32_DB, "X32 dB"))
                ),
                cls="seg seg-radios",
                role="radiogroup",
                aria_labelledby="display-label",
            ),
            P("X32 dB uses the console's fader law: 75 % of travel is 0 dB.", cls="hint"),
            cls="field",
        )
        unit = "dB" if law is DisplayLaw.X32_DB else "%"
        fields += [
            display,
            Div(
                Label("Keyboard step", fr="f-step", cls="label"),
                Div(
                    Input(
                        type="text",
                        inputmode="decimal",
                        name="step",
                        id="f-step",
                        value=draft.step,
                        cls="input tnum",
                        placeholder="1",
                        **_aria(draft.errors, "step", "f-step", hint=True),
                    ),
                    Span("%", cls="input-suffix", aria_hidden="true"),
                    cls="input-group",
                ),
                P("Arrow-key nudge, as a share of the fader's travel.", cls="hint", id="f-step-hint"),
                _err(draft.errors, "step", "f-step"),
                cls="field",
            ),
            Div(
                Label("Hard limit", fr="f-hard_max", cls="label"),
                Div(
                    Input(
                        type="text",
                        inputmode="decimal",
                        name="hard_max",
                        id="f-hard_max",
                        value=draft.hard_max,
                        cls="input tnum",
                        placeholder="None",
                        **_aria(draft.errors, "hard_max", "f-hard_max", hint=True),
                    ),
                    Span(unit, cls="input-suffix", aria_hidden="true"),
                    cls="input-group",
                ),
                P(
                    "An absolute cap for everyone, admins included. Empty = full range.",
                    cls="hint",
                    id="f-hard_max-hint",
                ),
                _err(draft.errors, "hard_max", "f-hard_max"),
                cls="field",
            ),
        ]
    else:
        hidden += [
            Input(type="hidden", name="display", value=draft.display),
            Input(type="hidden", name="step", value=draft.step),
            Input(type="hidden", name="hard_max", value=draft.hard_max),
        ]
    hidden.append(Input(type="hidden", name="settle_s", value=draft.settle))
    checks = [
        Label(
            Input(
                type="checkbox",
                name="reassert_on",
                value=d.id,
                checked=d.id in draft.reassert_on,
                cls="check-input",
            ),
            Span(d.name, Span(f" · {d.id}", cls="muted")),
            cls="check",
        )
        for d in devices
    ]
    fields.append(
        Div(
            Span("Re-send when back online", cls="label", id="reassert-label"),
            Div(*checks, cls="check-list", role="group", aria_labelledby="reassert-label")
            if checks
            else P("No devices yet.", cls="hint"),
            P(
                "Re-sends the last value when one of these devices comes back online (e.g. a lighting desk "
                "that resets its master on restart).",
                cls="hint",
            ),
            _err(draft.errors, "reassert_on", "reassert"),
            cls="field field-wide",
        )
    )
    return Card(
        *hidden, Div(*fields, cls="form-grid behaviour-grid"), title="Behaviour", cls="behaviour-card"
    )


def ControlEditor(
    draft: ControlDraft,
    devices: Sequence[Device],
    *,
    url: str,
    editable: bool,
    creating: bool,
    focus: str | None = None,
    dirty: bool = False,
    blocked: Sequence[Issue] = (),
    hints: Mapping[str, str] | None = None,
) -> Any:
    """The whole control form (swapped as one piece by every operation and by save)."""
    kind = draft.control_kind
    hints = hints or {}
    datalists: set[tuple[str, str]] = set()
    errors = draft.errors
    summary_items: list[ErrorItem] = [(_ERROR_TARGETS.get(k), m) for k, m in errors.items()]
    if draft.error_count() and not summary_items:
        summary_items = ["Some options or bindings need attention (marked below)."]
    basics = Card(
        # an edit operation (``focus``) puts focus where the edit happened instead
        ErrorSummary(summary_items, autofocus=focus is None) if summary_items else "",
        _issue_lines(draft.issues),
        Div(
            Div(
                Label(
                    "Id", Span("*", cls="req", aria_hidden="true") if creating else "", fr="f-id", cls="label"
                ),
                Input(
                    type="text",
                    name="id",
                    id="f-id",
                    value=draft.id,
                    cls="input mono-input",
                    readonly=not creating,
                    required=creating,
                    maxlength="64",
                    autocomplete="off",
                    spellcheck="false",
                    placeholder="hall.volume",
                    **_aria(errors, "id", "f-id", hint=True),
                ),
                P(
                    "Stable dotted id that panels and the API refer to."
                    if creating
                    else "Fixed once created: panels and the API refer to it.",
                    cls="hint",
                    id="f-id-hint",
                ),
                _err(errors, "id", "f-id"),
                cls="field",
            ),
            Div(
                Label("Label", Span("*", cls="req", aria_hidden="true"), fr="f-label", cls="label"),
                Input(
                    type="text",
                    name="label",
                    id="f-label",
                    value=draft.label,
                    cls="input",
                    maxlength="80",
                    required=True,
                    autocomplete="off",
                    placeholder="Volume",
                    **_aria(errors, "label", "f-label"),
                ),
                _err(errors, "label", "f-label"),
                cls="field",
            ),
            IconField("icon", draft.icon, field_id="f-icon", error=errors.get("icon")),
            cls="form-grid basics-grid",
        ),
        _kind_field(draft, url=url, editable=editable),
        title="Basics",
        cls="basics-card",
    )
    if kind is ControlKind.SCENE_GROUP:
        items = [
            _option_card(
                o,
                i,
                count=len(draft.options),
                devices=devices,
                url=url,
                editable=editable,
                focus=focus,
                datalists=datalists,
                hints=hints,
            )
            for i, o in enumerate(draft.options)
        ]
        main = Card(
            Ol(*items, cls="opt-list", role="list")
            if items
            else P("No options yet. Each option is one tile on the wall panel.", cls="layout-empty"),
            Input(type="hidden", name="opt-count", value=str(len(draft.options))),
            Button(
                Icon("plus"),
                Span("Add option"),
                type="button",
                cls="btn btn-sm add-row",
                id="add-opt",
                hx_post=url,
                hx_vals='{"op": "add-opt"}',
                hx_target=f"#{EDITOR_ID}",
                hx_swap="outerHTML",
                hx_sync=f"#{EDITOR_ID}:queue last",
                autofocus=focus == "add-opt",
            )
            if editable
            else "",
            _hidden_bindings(draft.bindings, "b-"),
            title="Options",
            sub="One tile each · every option needs a binding that sends",
            cls="options-card",
        )
    else:
        main = Card(
            _bindings_block(
                draft.bindings,
                "b-",
                kind=kind,
                devices=devices,
                url=url,
                editable=editable,
                focus=focus,
                add_op="add-b",
                add_id="add-b",
                remove_op="rm-b",
                datalists=datalists,
                hints=hints,
            ),
            _hidden_options(draft.options),
            title="Bindings",
            sub="Where this control meets a device · the first one that reads is the state",
            cls="bindings-card",
        )
    loaders = [
        Datalist(
            id=f"dl-{dom_id(device_id)}-{kind_value}",
            hx_get=f"/admin/devices/{device_id}/points?kind={kind_value}",
            hx_trigger="load",
            hx_target="this",
            hx_swap="outerHTML",
        )
        for device_id, kind_value in sorted(datalists)
    ]
    footer = (
        Div(
            Span(
                Span(cls="dot", aria_hidden="true"), Span("Unsaved changes"), cls="save-state is-dirty-note"
            ),
            Span("Saving checks the bindings against the running devices.", cls="save-hint"),
            Button(
                Icon("alert-triangle"),
                Span("Save anyway"),
                type="button",
                id=f"{EDITOR_ID}-force",
                cls="btn btn-danger-ghost js-save",
                hx_post=url,
                hx_vals='{"force": "1"}',
                hx_target=f"#{EDITOR_ID}",
                hx_swap="outerHTML",
                hx_sync=f"#{EDITOR_ID}:queue last",
            )
            if blocked
            else "",
            Button(
                Icon("save"),
                Span("Create control" if creating else "Save control"),
                type="submit",
                cls="btn btn-primary js-save",
            ),
            cls="save-bar",
        )
        if editable
        else ""
    )
    blocked_note: Any = ""
    if blocked:
        blocked_note = Div(
            P(
                Icon("alert-triangle"),
                Span("Not saved: this change would leave the control unusable."),
                cls="blocked-title",
            ),
            Div(
                *(P(Icon("x-circle"), Span(short_message(i)), cls="inline-issue is-error") for i in blocked),
                cls="inline-issues",
            ),
            P(
                "Fix the problems, or use “Save anyway”: panels then show the control as “Needs setup”."
                if all(i.control_id for i in blocked)
                else "Fix the problems (a panel layout is fixed in Panels), or use “Save anyway”: the "
                "affected panels then show the control disabled.",
                cls="hint",
            ),
            cls="blocked-note",
            role="alert",
        )
    return Form(
        Fieldset(
            blocked_note,
            Notice(draft.notice, tone="warn") if draft.notice else "",
            basics,
            _behaviour_card(draft, devices, url=url),
            main,
            disabled=not editable,
            cls="plain-fieldset cfg-stack",
        ),
        *loaders,
        footer,
        id=EDITOR_ID,
        cls="control-editor" + (" is-dirty" if dirty else ""),
        hx_post=url,
        hx_target="this",
        hx_swap="outerHTML",
        hx_sync="this:queue last",
        hx_disabled_elt="find .js-save",
        hx_disinherit="*",
        data_dirty_track=True if editable else None,
    )


def _hidden_bindings(rows: Sequence[BindingDraft], prefix: str) -> Any:
    """Keep bindings typed for another kind while the kind is switched (dropped on save)."""
    fields: list[Any] = [Input(type="hidden", name=f"{prefix}count", value=str(len(rows)))]
    for j, row in enumerate(rows):
        p = f"{prefix}{j}-"
        fields += [
            Input(type="hidden", name=f"{p}device", value=row.device),
            Input(type="hidden", name=f"{p}address", value=row.address),
            Input(type="hidden", name=f"{p}role", value=row.role),
            Input(type="hidden", name=f"{p}min", value=row.min),
            Input(type="hidden", name=f"{p}max", value=row.max),
            Input(type="hidden", name=f"{p}params", value=json.dumps(row.params)) if row.params else "",
        ]
    return Div(*fields, hidden=True)


def _hidden_options(options: Sequence[OptionDraft]) -> Any:
    fields: list[Any] = [Input(type="hidden", name="opt-count", value=str(len(options)))]
    for i, option in enumerate(options):
        p = f"opt-{i}-"
        fields += [
            Input(type="hidden", name=f"{p}key", value=option.key),
            Input(type="hidden", name=f"{p}label", value=option.label),
            Input(type="hidden", name=f"{p}icon", value=option.icon),
            Input(type="hidden", name=f"{p}confirm", value=option.confirm),
            _hidden_bindings(option.bindings, f"{p}b-"),
        ]
    return Div(*fields, hidden=True)


def hint_keys(draft: ControlDraft) -> list[tuple[str, BindingDraft]]:
    """``(prefix, row)`` for every binding row the editor will render (for address hints)."""
    if draft.control_kind is ControlKind.SCENE_GROUP:
        return [(f"opt-{i}-b-{j}-", b) for i, o in enumerate(draft.options) for j, b in enumerate(o.bindings)]
    return [(f"b-{j}-", b) for j, b in enumerate(draft.bindings)]
