"""Form building blocks for admin pages: labelled fields with hints and errors, and buttons.

Every control is wired for assistive tech: the ``<label for>`` names it, ``aria-describedby`` points
at its hint and error, and ``aria-invalid`` marks an error. Password inputs never echo a value back.
Use :func:`ErrorSummary` at the top of a form that failed validation: it takes focus when it arrives
(``autofocus``: the browser on a page load, htmx after a swap) and links each error to its field.

Field ids default to ``f-<name>``; pass ``id=`` when the same name appears twice on one page.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, Final

from fasthtml.common import A, Div, Input, Label, Li, Option, P, Span, Textarea, Ul
from fasthtml.common import Select as SelectEl

from automation_server.web.components.icons import Icon
from automation_server.web.components.primitives import Btn

__all__ = [
    "ERROR_SUMMARY_TITLE",
    "Checkbox",
    "ErrorItem",
    "ErrorSummary",
    "Field",
    "FormActions",
    "FormField",
    "NumberInput",
    "PasswordInput",
    "Select",
    "SubmitButton",
    "TextArea",
    "TextInput",
]

SelectOptions = Sequence[tuple[str, str]] | Sequence[str]
ErrorItem = str | tuple[str | None, str]
"""One :func:`ErrorSummary` entry: a message, or ``(field_id, message)`` to link it to its field."""

ERROR_SUMMARY_TITLE: Final = "Please fix the following"
"""The one heading every form's error summary uses."""


def _field_id(name: str, id: str | None) -> str:
    return id or f"f-{name}"


def _control_attrs(field_id: str, *, hint: str | None, error: str | None, required: bool) -> dict[str, Any]:
    described = [f"{field_id}-hint"] if hint else []
    if error:
        described.append(f"{field_id}-error")
    return {
        "id": field_id,
        "required": required,
        "aria_invalid": "true" if error else None,
        "aria_describedby": " ".join(described) or None,
    }


def Field(
    label: str,
    control: Any,
    *,
    field_id: str,
    hint: str | None = None,
    error: str | None = None,
    required: bool = False,
    cls: str = "",
) -> Any:
    """Label + control + hint + error. The control must carry ``id=field_id`` (the helpers do)."""
    return Div(
        Label(label, Span("*", cls="req", aria_hidden="true") if required else "", fr=field_id, cls="label"),
        control,
        P(hint, id=f"{field_id}-hint", cls="hint") if hint else "",
        P(Icon("alert-circle"), Span(error), id=f"{field_id}-error", cls="field-error") if error else "",
        cls=" ".join(c for c in ("field", "has-error" if error else "", cls) if c),
    )


def TextInput(
    name: str,
    *,
    label: str,
    value: str | None = None,
    type: str = "text",
    hint: str | None = None,
    error: str | None = None,
    required: bool = False,
    id: str | None = None,
    **attrs: Any,
) -> Any:
    """A single-line text field (``type`` may be ``email``, ``url``, ``search``...)."""
    if type == "password":
        return PasswordInput(name, label=label, hint=hint, error=error, required=required, id=id, **attrs)
    field_id = _field_id(name, id)
    control = Input(
        type=type,
        name=name,
        value=value or "",
        cls="input",
        **_control_attrs(field_id, hint=hint, error=error, required=required),
        **attrs,
    )
    return Field(label, control, field_id=field_id, hint=hint, error=error, required=required)


def PasswordInput(
    name: str,
    *,
    label: str,
    autocomplete: str = "current-password",
    hint: str | None = None,
    error: str | None = None,
    required: bool = False,
    id: str | None = None,
    **attrs: Any,
) -> Any:
    """A password field. It never renders a value, even after a failed submit."""
    attrs.pop("value", None)
    field_id = _field_id(name, id)
    control = Input(
        type="password",
        name=name,
        cls="input",
        autocomplete=autocomplete,
        spellcheck="false",
        autocapitalize="off",
        **_control_attrs(field_id, hint=hint, error=error, required=required),
        **attrs,
    )
    return Field(label, control, field_id=field_id, hint=hint, error=error, required=required)


def NumberInput(
    name: str,
    *,
    label: str,
    value: float | int | str | None = None,
    min: float | int | None = None,
    max: float | int | None = None,
    step: float | int | str | None = None,
    unit: str | None = None,
    hint: str | None = None,
    error: str | None = None,
    required: bool = False,
    id: str | None = None,
    **attrs: Any,
) -> Any:
    """A number field, with an optional unit suffix ("s", "dB", "%")."""
    field_id = _field_id(name, id)
    control: Any = Input(
        type="number",
        name=name,
        value="" if value is None else str(value),
        min=None if min is None else str(min),
        max=None if max is None else str(max),
        step=None if step is None else str(step),
        inputmode="decimal",
        cls="input tnum",
        **_control_attrs(field_id, hint=hint, error=error, required=required),
        **attrs,
    )
    if unit:
        control = Div(control, Span(unit, cls="input-suffix", aria_hidden="true"), cls="input-group")
    return Field(label, control, field_id=field_id, hint=hint, error=error, required=required)


def Select(
    name: str,
    *,
    label: str,
    options: SelectOptions,
    value: str | None = None,
    hint: str | None = None,
    error: str | None = None,
    required: bool = False,
    id: str | None = None,
    **attrs: Any,
) -> Any:
    """A native ``<select>``; ``options`` are ``(value, label)`` pairs or plain strings."""
    field_id = _field_id(name, id)
    pairs = [(o, o) if isinstance(o, str) else (o[0], o[1]) for o in options]
    control = Div(
        SelectEl(
            *(Option(text, value=val, selected=val == value) for val, text in pairs),
            name=name,
            cls="input",
            **_control_attrs(field_id, hint=hint, error=error, required=required),
            **attrs,
        ),
        Icon("chevron-down", cls="icon select-chevron"),
        cls="select-wrap",
    )
    return Field(label, control, field_id=field_id, hint=hint, error=error, required=required)


def TextArea(
    name: str,
    *,
    label: str,
    value: str | None = None,
    rows: int = 4,
    hint: str | None = None,
    error: str | None = None,
    required: bool = False,
    id: str | None = None,
    **attrs: Any,
) -> Any:
    """A multi-line text field."""
    field_id = _field_id(name, id)
    control = Textarea(
        value or "",
        name=name,
        rows=str(rows),
        cls="input",
        **_control_attrs(field_id, hint=hint, error=error, required=required),
        **attrs,
    )
    return Field(label, control, field_id=field_id, hint=hint, error=error, required=required)


def Checkbox(
    name: str,
    *,
    label: str,
    checked: bool = False,
    value: str = "on",
    hint: str | None = None,
    error: str | None = None,
    id: str | None = None,
    **attrs: Any,
) -> Any:
    """A checkbox with its label to the right."""
    field_id = _field_id(name, id)
    box = Label(
        Input(
            type="checkbox",
            name=name,
            value=value,
            checked=checked,
            cls="check-input",
            **_control_attrs(field_id, hint=hint, error=error, required=False),
            **attrs,
        ),
        Span(label),
        cls="check",
        fr=field_id,
    )
    return Div(
        box,
        P(hint, id=f"{field_id}-hint", cls="hint") if hint else "",
        P(Icon("alert-circle"), Span(error), id=f"{field_id}-error", cls="field-error") if error else "",
        cls="field has-error" if error else "field",
    )


def FormActions(*buttons: Any) -> Any:
    """The right-aligned button row at the end of a form."""
    return Div(*buttons, cls="form-actions")


# --------------------------------------------------------------------------- original contract
def FormField(
    label: str,
    name: str,
    *,
    type: str = "text",
    value: str | None = None,
    required: bool = False,
    hint: str | None = None,
    error: str | None = None,
    **attrs: Any,
) -> Any:
    """A labelled ``<input>`` (``type="password"`` never echoes ``value``)."""
    return TextInput(
        name, label=label, value=value, type=type, hint=hint, error=error, required=required, **attrs
    )


def SubmitButton(label: str, **attrs: Any) -> Any:
    """The form's primary submit button."""
    return Btn(label, variant="primary", type="submit", **attrs)


def ErrorSummary(
    errors: Iterable[ErrorItem], *, title: str = ERROR_SUMMARY_TITLE, autofocus: bool = True
) -> Any:
    """An alert listing every validation error (empty string when there are none).

    An item given as ``(field_id, message)`` is a link to ``#field_id``: following it moves focus to
    the field. ``autofocus`` moves keyboard and screen-reader focus to the summary when it arrives,
    instead of leaving it on the page body; pass ``False`` where something else takes focus (or for
    a static demo).
    """
    items = []
    for item in errors:
        target, message = (None, item) if isinstance(item, str) else item
        items.append(Li(A(message, href=f"#{target}") if target else message))
    if not items:
        return ""
    return Div(
        P(Icon("alert-circle"), Span(title), cls="error-summary-title"),
        Ul(*items),
        role="alert",
        tabindex="-1",
        autofocus=autofocus,
        cls="error-summary",
    )
