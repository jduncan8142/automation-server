"""The panel layout editor: the ``main`` and ``advanced`` sections as ordered placement lists.

Each placement row has a control picker, a cap (levels only: shown in **dB** for ``x32_db`` controls and
in **%** for ``percent`` ones, stored as ``max_level`` 0..1 through ``core.mapping``), a paired mute
picker (levels only), the looks shown (scene groups only: a checkbox per option, stored as the
placement's ``options``; every box ticked stores ``None`` so looks added later appear too), a label
override, and move up / move down / remove buttons; each section has an "Add control" button.

The editor is one ``<form>`` and a small server-side state machine: every edit operation (``op`` =
``add:<section>``, ``remove:<section>:<i>``, ``up:…``, ``down:…``, ``refresh``) posts the whole form and
gets the re-rendered editor back, so unsaved edits survive and nothing depends on client-side state.
Saving (no ``op``) parses, validates (inline errors per row) and stores.

Field names are indexed by position: ``<section>-count`` and ``<section>-<i>-control|cap|mute|label``,
the multi-valued ``<section>-<i>-opt`` (one per ticked look), plus hidden fields per row: ``-was`` (the
control the row showed when it was rendered), ``-cap_law`` (the unit the cap text is in) and, on scene
group rows, ``-opt_set`` (the look boxes were on the form, so "none posted" means "none ticked"). When a
row's control changes, the cap is converted into the new control's unit (a 0 dB cap becomes 75 %, never
"0 %"), dropped for controls without a cap, the mute pairing is cleared and the looks reset to all; a
level newly placed on the **main** (public) page starts capped at 0 dB / 75 %.
Caps keep their exact stored value when the shown number was not changed (``0.75`` stays ``0.75``
instead of becoming the 0 dB grid step ``767/1023``).

A section holds at most :data:`MAX_ROWS` placements; a longer stored layout is shown in full and refused
on save with an inline error (never silently truncated).
"""

from __future__ import annotations

import contextlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from fasthtml.common import (
    H3,
    Button,
    Div,
    Fieldset,
    Form,
    Input,
    Label,
    Legend,
    Li,
    Ol,
    Optgroup,
    Option,
    P,
    Span,
)
from fasthtml.common import Select as SelectEl
from starlette.datastructures import FormData

from automation_server.core.issues import Issue
from automation_server.core.mapping import clamp01, x32_float_to_db
from automation_server.core.model import Control, ControlKind, DisplayLaw, Placement, Section
from automation_server.web.components.icons import Icon
from automation_server.web.components.slider import display_level
from automation_server.web.pages.admin._config.common import (
    KIND_LABELS,
    MINUS_INF,
    IssueList,
    Notice,
    parse_level,
    plural,
    text_field,
)

__all__ = [
    "SECTION_TEXT",
    "LayoutEditor",
    "LayoutState",
    "PlacementRow",
    "apply_op",
    "cap_text",
    "parse_rows",
    "placements_from_state",
    "state_from_panel",
]

SECTIONS: Final = (Section.MAIN, Section.ADVANCED)
SECTION_TEXT: Final[Mapping[Section, tuple[str, str]]] = {
    Section.MAIN: ("Main page", "What everyone at the panel sees and can use."),
    Section.ADVANCED: ("Advanced", "Behind the PIN. Caps here apply while a kiosk is unlocked."),
}
MAX_ROWS: Final = 64
"""Placements per section the editor accepts (a longer stored layout is refused on save, not cut)."""
PARSE_LIMIT: Final = 256
"""Rows read from one posted section at most (a sanity bound against oversized posts)."""
DEFAULT_MAIN_CAP: Final = 0.75
"""Cap given to a level newly placed on the public main page: 0 dB (x32_db) / 75 % (percent)."""
EDITOR_ID: Final = "layout-editor"


@dataclass(slots=True)
class PlacementRow:
    """One placement as typed in the form (raw strings; validated on save)."""

    control: str = ""
    cap: str = ""
    mute: str = ""
    label: str = ""
    law: str = ""
    """The display law the cap text is written in ('' for rows without a cap)."""
    was: str | None = None
    """The control the row showed when it was rendered (None when the form did not say)."""
    looks: tuple[str, ...] | None = None
    """Scene groups: the ticked option keys (None = every look, the placement's ``options = None``)."""
    errors: dict[str, str] = field(default_factory=dict)


LayoutState = dict[Section, list[PlacementRow]]


# --------------------------------------------------------------------------- caps
def _law(control: Control | None) -> DisplayLaw | None:
    """The display law of a level control (None for other kinds)."""
    if control is None or control.kind is not ControlKind.LEVEL:
        return None
    return control.params.display


def _trim(value: float) -> str:
    text = f"{round(value, 1):.1f}".removesuffix(".0")
    return "0" if text == "-0" else text


def cap_text(level: float | None, law: DisplayLaw | None) -> str:
    """A stored ``max_level`` in display units (``"0"`` dB, ``"5"`` dB, ``"75"`` %); '' for none."""
    if level is None or law is None:
        return ""
    if law is DisplayLaw.X32_DB:
        db = x32_float_to_db(level)
        return MINUS_INF if db == -math.inf else _trim(db)
    return _trim(clamp01(level) * 100.0)


def _parse_cap(text: str, law: DisplayLaw) -> float:
    """Display units → ``max_level`` (raises ``ValueError`` with a readable message)."""
    return parse_level(text, law)


def _typed_law(text: str) -> DisplayLaw | None:
    try:
        return DisplayLaw(text) if text else None
    except ValueError:
        return None


def _reconcile(section: Section, row: PlacementRow, controls: Mapping[str, Control]) -> None:
    """Keep a row's cap and mute meaningful for the control it now shows (see the module docstring)."""
    control = controls.get(row.control)
    law = _law(control)
    changed = row.was is not None and row.was != row.control
    if changed or control is None or control.kind is not ControlKind.SCENE_GROUP:
        row.looks = None  # a different control (or no looks to pick): show every look
    if law is None:
        if changed:
            row.cap = row.mute = ""
        row.law = ""
        return
    typed = _typed_law(row.law)
    if row.cap and typed is not None and typed is not law:
        with contextlib.suppress(ValueError):  # unparsable text stays: validation reports it
            row.cap = cap_text(_parse_cap(row.cap, typed), law)
    elif row.cap and changed and typed is None:
        row.cap = ""  # text carried by a row whose control had no cap
    if changed and row.was:
        row.mute = ""  # a different control: its old mute pairing does not carry over
    if changed and section is Section.MAIN and not row.cap:
        row.cap = cap_text(DEFAULT_MAIN_CAP, law)
    row.law = law.value


# --------------------------------------------------------------------------- state
def state_from_panel(placements: Sequence[Placement], controls: Mapping[str, Control]) -> LayoutState:
    state: LayoutState = {s: [] for s in SECTIONS}
    for section in SECTIONS:
        rows = sorted((p for p in placements if p.section is section), key=lambda p: p.position)
        for p in rows:
            control = controls.get(p.control)
            law = _law(control)
            state[section].append(
                PlacementRow(
                    control=p.control,
                    cap=cap_text(p.max_level, law),
                    mute=p.mute or "",
                    label=p.label_override or "",
                    law=law.value if law is not None else "",
                    was=p.control,
                    looks=_stored_looks(p, control),
                )
            )
    return state


def _stored_looks(placement: Placement, control: Control | None) -> tuple[str, ...] | None:
    """The boxes to tick for a stored placement: what it really shows (unknown keys dropped). A filter
    with no known key fails closed (:meth:`Placement.shown_options`): no box is ticked, and saving asks
    for a choice instead of quietly showing every look."""
    if control is None or control.kind is not ControlKind.SCENE_GROUP:
        return None
    filtered = placement.option_filter(control)
    return None if filtered is None else tuple(o.key for o in control.options if o.key in filtered)


def parse_rows(form: FormData, controls: Mapping[str, Control] | None = None) -> LayoutState:
    """The rows of both sections, in form order (no validation).

    With ``controls``, each row whose control changed since it was rendered is reconciled (cap unit,
    mute pairing, the main page's default cap)."""
    state: LayoutState = {s: [] for s in SECTIONS}
    for section in SECTIONS:
        try:
            count = int(text_field(form, f"{section.value}-count") or 0)
        except ValueError:
            count = 0
        for i in range(max(0, min(count, PARSE_LIMIT))):
            prefix = f"{section.value}-{i}"
            was = form.get(f"{prefix}-was")
            looks = None
            if form.get(f"{prefix}-opt_set"):  # the look boxes were shown: none posted = none ticked
                posted = (v.strip()[:64] for v in form.getlist(f"{prefix}-opt") if isinstance(v, str))
                looks = tuple(dict.fromkeys(v for v in posted if v))[:PARSE_LIMIT]
            row = PlacementRow(
                control=text_field(form, f"{prefix}-control", max_len=64),
                cap=text_field(form, f"{prefix}-cap", max_len=16),
                mute=text_field(form, f"{prefix}-mute", max_len=64),
                label=text_field(form, f"{prefix}-label", max_len=120),
                law=text_field(form, f"{prefix}-cap_law", max_len=16),
                was=was.strip()[:64] if isinstance(was, str) else None,
                looks=looks,
            )
            if controls is not None:
                _reconcile(section, row, controls)
            state[section].append(row)
    return state


def apply_op(state: LayoutState, op: str) -> tuple[LayoutState, str | None, str | None]:
    """Apply one edit operation; returns the new state, the id of the element to focus and a notice
    for an operation that could not be done."""
    parts = op.split(":")
    try:
        section = Section(parts[1]) if len(parts) > 1 else None
    except ValueError:
        return state, None, None
    if section is None:
        return state, None, None
    rows = state[section]
    action = parts[0]
    if action == "add":
        if len(rows) >= MAX_ROWS:
            title = SECTION_TEXT[section][0]
            return state, f"add-{section.value}", f"{title} holds at most {MAX_ROWS} controls."
        rows.append(PlacementRow(was=""))
        return state, f"{section.value}-{len(rows) - 1}-control", None
    try:
        index = int(parts[2])
    except (IndexError, ValueError):
        return state, None, None
    if not 0 <= index < len(rows):
        return state, None, None
    if action == "remove":
        rows.pop(index)
        return state, f"add-{section.value}", None
    if action == "up" and index > 0:
        rows[index - 1], rows[index] = rows[index], rows[index - 1]
        focus = f"{section.value}-{index - 1}-up" if index - 1 > 0 else f"{section.value}-{index - 1}-down"
        return state, focus, None
    if action == "down" and index < len(rows) - 1:
        rows[index + 1], rows[index] = rows[index], rows[index + 1]
        last = index + 1 == len(rows) - 1
        focus = f"{section.value}-{index + 1}-up" if last else f"{section.value}-{index + 1}-down"
        return state, focus, None
    return state, None, None


def placements_from_state(
    state: LayoutState, controls: Mapping[str, Control], existing: Sequence[Placement] = ()
) -> tuple[list[Placement], bool]:
    """Validate the rows and build placements; errors are written onto the rows.

    Returns ``(placements, ok)``. ``existing`` (the stored placements) keeps exact caps whose display
    text was not changed.
    """
    placements: list[Placement] = []
    ok = True
    for section in SECTIONS:
        seen: set[str] = set()
        for position, row in enumerate(state[section]):
            row.errors = {}
            control = controls.get(row.control)
            if position >= MAX_ROWS:
                row.errors["control"] = f"A section holds at most {MAX_ROWS} controls: remove this one"
            elif not row.control:
                row.errors["control"] = "Pick a control, or remove this row"
            elif control is None:
                row.errors["control"] = "This control no longer exists"
            elif row.control in seen:
                row.errors["control"] = "Already placed in this section"
            seen.add(row.control)
            max_level: float | None = None
            law = _law(control)
            if law is not None and row.cap:
                try:
                    max_level = _parse_cap(row.cap, law)
                except ValueError as exc:
                    row.errors["cap"] = str(exc)
                else:
                    old = next(
                        (p for p in existing if p.section is section and p.control == row.control), None
                    )
                    if (
                        old is not None
                        and old.max_level is not None
                        and cap_text(old.max_level, law) == cap_text(max_level, law)
                    ):
                        max_level = old.max_level
            mute: str | None = None
            if law is not None and row.mute:
                paired = controls.get(row.mute)
                if paired is None or paired.kind is not ControlKind.MUTE:
                    row.errors["mute"] = "Pick a mute control"
                else:
                    mute = row.mute
            options = _checked_looks(row, control)
            label = row.label or None
            if label is not None and len(label) > 80:
                row.errors["label"] = "At most 80 characters"
            if row.errors:
                ok = False
                continue
            placements.append(
                Placement(
                    control=row.control,
                    section=section,
                    position=position,
                    max_level=max_level,
                    mute=mute,
                    label_override=label,
                    options=options,
                )
            )
    return placements, ok


def _checked_looks(row: PlacementRow, control: Control | None) -> tuple[str, ...] | None:
    """A scene group row's ticked looks as the placement's ``options`` (errors go onto the row): every
    look ticked is ``None``, so looks added to the control later appear on this placement too."""
    if row.looks is None or control is None or control.kind is not ControlKind.SCENE_GROUP:
        return None
    keys = [o.key for o in control.options]
    if not row.looks:
        row.errors["opt"] = "Tick at least one look"
        return None
    unknown = [key for key in row.looks if key not in keys]
    if unknown:
        row.errors["opt"] = f"{control.label} has no look {unknown[0]!r} any more: tick again"
        return None
    if set(row.looks) == set(keys):
        return None
    return tuple(key for key in keys if key in row.looks)


# --------------------------------------------------------------------------- rendering
def _names(controls: Sequence[Control]) -> dict[str, str]:
    """Option text per control: its label, plus the id only where two controls share a label (long
    "label — dotted.id" texts were cut off in the narrow selects)."""
    counts: dict[str, int] = {}
    for c in controls:
        counts[c.label.casefold()] = counts.get(c.label.casefold(), 0) + 1
    return {c.id: c.label if counts[c.label.casefold()] == 1 else f"{c.label} · {c.id}" for c in controls}


def _control_options(controls: Sequence[Control], selected: str, names: Mapping[str, str]) -> list[Any]:
    groups: list[Any] = [Option("Choose a control…", value="", selected=not selected)]
    for kind in ControlKind:
        members = [c for c in controls if c.kind is kind]
        if not members:
            continue
        groups.append(
            Optgroup(
                *(Option(names[c.id], value=c.id, selected=c.id == selected) for c in members),
                label=KIND_LABELS[kind][1],
            )
        )
    if selected and all(c.id != selected for c in controls):
        groups.append(Option(f"{selected} (missing)", value=selected, selected=True))
    return groups


def _mute_options(controls: Sequence[Control], selected: str, names: Mapping[str, str]) -> list[Any]:
    mutes = [c for c in controls if c.kind is ControlKind.MUTE]
    options = [Option("No mute button", value="", selected=not selected)]
    options += [Option(names[c.id], value=c.id, selected=c.id == selected) for c in mutes]
    if selected and all(c.id != selected for c in mutes):
        options.append(Option(f"{selected} (not a mute)", value=selected, selected=True))
    return options


def _err(row: PlacementRow, key: str, field_id: str) -> Any:
    message = row.errors.get(key)
    if not message:
        return ""
    return P(Icon("alert-circle"), Span(message), cls="field-error", id=f"{field_id}-error")


def _invalid(row: PlacementRow, key: str, field_id: str, *, note: bool = False) -> dict[str, Any]:
    described = ([f"{field_id}-error"] if key in row.errors else []) + ([f"{field_id}-note"] if note else [])
    return {
        "aria_invalid": "true" if key in row.errors else None,
        "aria_describedby": " ".join(described) or None,
    }


def _cap_note(section: Section, row: PlacementRow, control: Control, law: DisplayLaw) -> str | None:
    """A non-blocking warning about a level row's cap (None when there is nothing to say)."""
    if "cap" in row.errors:
        return None
    if not row.cap:
        if section is not Section.MAIN:
            return None
        top = display_level(control.params.hard_max, law)
        return f"No cap: anyone at the panel can raise this to {top}."
    try:
        level = _parse_cap(row.cap, law)
    except ValueError:
        return None
    if level <= 0.0:
        return "Capped at the bottom: panel users cannot raise this at all."
    return None


def _tool(
    icon: str, label: str, op: str, *, url: str, element_id: str, focus: str | None, disabled: bool = False
) -> Any:
    return Button(
        Icon(icon),
        type="button",
        cls="icon-btn tool-btn" + (" is-danger" if icon == "trash-2" else ""),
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


def _row(
    section: Section,
    index: int,
    row: PlacementRow,
    *,
    count: int,
    controls: Sequence[Control],
    by_id: Mapping[str, Control],
    names: Mapping[str, str],
    url: str,
    editable: bool,
    focus: str | None,
) -> Any:
    prefix = f"{section.value}-{index}"
    control = by_id.get(row.control)
    law = _law(control)
    kind = control.kind if control is not None else None
    control_id = f"{prefix}-control"
    picker = SelectEl(
        *_control_options(controls, row.control, names),
        name=control_id,
        id=control_id,
        cls="input",
        aria_label=f"Control {index + 1}",
        hx_post=url,
        hx_trigger="change",
        hx_vals='{"op": "refresh"}',
        hx_target=f"#{EDITOR_ID}",
        hx_swap="outerHTML",
        hx_sync=f"#{EDITOR_ID}:queue last",
        autofocus=control_id == focus,
        **_invalid(row, "control", control_id),
    )
    tools = (
        Div(
            _tool(
                "chevron-up",
                "Move up",
                f"up:{section.value}:{index}",
                url=url,
                element_id=f"{prefix}-up",
                focus=focus,
                disabled=index == 0,
            ),
            _tool(
                "chevron-down",
                "Move down",
                f"down:{section.value}:{index}",
                url=url,
                element_id=f"{prefix}-down",
                focus=focus,
                disabled=index == count - 1,
            ),
            _tool(
                "trash-2",
                "Remove",
                f"remove:{section.value}:{index}",
                url=url,
                element_id=f"{prefix}-remove",
                focus=focus,
            ),
            cls="place-tools",
        )
        if editable
        else ""
    )
    cap_id, mute_id, label_id = f"{prefix}-cap", f"{prefix}-mute", f"{prefix}-label"
    details: list[Any] = [
        Input(type="hidden", name=f"{prefix}-was", value=row.control),
        Input(type="hidden", name=f"{prefix}-cap_law", value=law.value if law is not None else ""),
    ]
    note = _cap_note(section, row, control, law) if control is not None and law is not None else None
    if law is not None:
        unit = "dB" if law is DisplayLaw.X32_DB else "%"
        details.append(
            Div(
                Label("Cap", fr=cap_id, cls="label"),
                Div(
                    Input(
                        type="text",
                        inputmode="decimal",
                        name=cap_id,
                        id=cap_id,
                        value=row.cap,
                        cls="input tnum",
                        placeholder="None",
                        autocomplete="off",
                        **_invalid(row, "cap", cap_id, note=note is not None),
                    ),
                    Span(unit, cls="input-suffix", aria_hidden="true"),
                    cls="input-group",
                ),
                _err(row, "cap", cap_id),
                cls="field place-cap",
            )
        )
        details.append(
            Div(
                Label("Mute button", fr=mute_id, cls="label"),
                Div(
                    SelectEl(
                        *_mute_options(controls, row.mute, names),
                        name=mute_id,
                        id=mute_id,
                        cls="input",
                        **_invalid(row, "mute", mute_id),
                    ),
                    Icon("chevron-down", cls="icon select-chevron"),
                    cls="select-wrap",
                ),
                _err(row, "mute", mute_id),
                cls="field place-mute",
            )
        )
    else:
        details.append(Input(type="hidden", name=cap_id, value=row.cap))
        details.append(Input(type="hidden", name=mute_id, value=row.mute))
    if control is not None and kind is ControlKind.SCENE_GROUP and control.options:
        details.append(_looks(prefix, row, control))
    if note is not None:
        details.append(P(Icon("alert-triangle"), Span(note), cls="field-note is-warn", id=f"{cap_id}-note"))
    details.append(
        Div(
            Label("Label", fr=label_id, cls="label"),
            Input(
                type="text",
                name=label_id,
                id=label_id,
                value=row.label,
                cls="input",
                placeholder=control.label if control is not None else "Control label",
                maxlength="80",
                autocomplete="off",
                **_invalid(row, "label", label_id),
            ),
            _err(row, "label", label_id),
            cls="field place-label",
        )
    )
    kind_word = KIND_LABELS[kind][0] if kind is not None else "Empty"
    icon = control.icon if control is not None and control.icon else _kind_icon(kind)
    return Li(
        Div(
            Span(str(index + 1), cls="place-pos tnum", aria_hidden="true"),
            Span(Icon(icon), cls="place-icon", aria_hidden="true"),
            Div(
                Div(picker, Icon("chevron-down", cls="icon select-chevron"), cls="select-wrap"),
                Span(control.id, cls="place-id") if control is not None else "",
                _err(row, "control", control_id),
                cls="place-picker",
            ),
            Span(kind_word, cls="place-kind"),
            tools,
            cls="place-main",
        ),
        Div(*details, cls="place-opts" + (" is-level" if law is not None else "")),
        cls="place-row" + (" has-error" if row.errors else ""),
        data_kind=kind.value if kind is not None else "",
    )


def _looks(prefix: str, row: PlacementRow, control: Control) -> Any:
    """A scene group row's "Looks shown" checkboxes (``<prefix>-opt``, one per option)."""
    looks_id = f"{prefix}-opt"
    ticked = set(row.looks) if row.looks is not None else {o.key for o in control.options}
    hint_id = f"{looks_id}-hint"
    described = " ".join([hint_id] + ([f"{looks_id}-error"] if "opt" in row.errors else []))
    return Fieldset(
        Legend("Looks shown", cls="label"),
        Input(type="hidden", name=f"{prefix}-opt_set", value="1"),
        Div(
            *(
                Label(
                    Input(
                        type="checkbox",
                        name=looks_id,
                        value=o.key,
                        id=f"{looks_id}-{j}",
                        checked=o.key in ticked,
                        cls="check-input",
                    ),
                    Span(o.label),
                    cls="check",
                    fr=f"{looks_id}-{j}",
                )
                for j, o in enumerate(control.options)
            ),
            cls="check-list",
        ),
        P(
            "Untick looks to keep them off this page. Choosing a shown look still turns off a hidden one.",
            cls="hint",
            id=hint_id,
        ),
        P(
            Icon("alert-triangle"),
            Span(
                "This page shows no look of this control (its looks were renamed or removed): "
                "tick the ones to show."
            ),
            cls="field-note is-warn",
        )
        if row.looks == () and "opt" not in row.errors
        else "",
        _err(row, "opt", looks_id),
        cls="field place-looks",
        id=looks_id,
        aria_describedby=described,
    )


def _kind_icon(kind: ControlKind | None) -> str:
    return (
        {
            ControlKind.SCENE_GROUP: "lightbulb",
            ControlKind.LEVEL: "sliders-horizontal",
            ControlKind.MUTE: "volume-x",
        }.get(kind, "circle-dashed")
        if kind is not None
        else "circle-dashed"
    )


def LayoutEditor(
    state: LayoutState,
    controls: Sequence[Control],
    *,
    url: str,
    editable: bool,
    focus: str | None = None,
    dirty: bool = False,
    error_count: int = 0,
    notice: str | None = None,
    issues: Sequence[Issue] = (),
) -> Any:
    """The whole editor form (swapped as one piece by every operation).

    ``issues`` are the live validation problems of this panel's layout (mute pairing, caps on controls
    that are not levels…), shown above the sections; ``notice`` explains an operation that was refused."""
    by_id = {c.id: c for c in controls}
    names = _names(controls)
    sections = []
    for section in SECTIONS:
        rows = state[section]
        title, sub = SECTION_TEXT[section]
        items = [
            _row(
                section,
                i,
                row,
                count=len(rows),
                controls=controls,
                by_id=by_id,
                names=names,
                url=url,
                editable=editable,
                focus=focus,
            )
            for i, row in enumerate(rows)
        ]
        sections.append(
            Div(
                Div(
                    H3(title, Span(str(len(rows)), cls="badge"), cls="layout-title"),
                    P(sub, cls="layout-sub"),
                    cls="layout-head",
                ),
                Ol(*items, cls="place-list", role="list")
                if items
                else P("Nothing placed yet.", cls="layout-empty"),
                Input(type="hidden", name=f"{section.value}-count", value=str(len(rows))),
                Button(
                    Icon("plus"),
                    Span("Add control"),
                    type="button",
                    cls="btn btn-ghost btn-sm add-row",
                    id=f"add-{section.value}",
                    hx_post=url,
                    hx_vals=f'{{"op": "add:{section.value}"}}',
                    hx_target=f"#{EDITOR_ID}",
                    hx_swap="outerHTML",
                    hx_sync=f"#{EDITOR_ID}:queue last",
                    autofocus=f"add-{section.value}" == focus,
                )
                if editable
                else "",
                cls="layout-section",
                data_section=section.value,
            )
        )
    footer = (
        Div(
            Span(
                Icon("alert-circle"),
                Span(f"{plural(error_count, 'row')} need{'s' if error_count == 1 else ''} attention"),
                cls="save-state is-error",
            )
            if error_count
            else "",
            Span(
                Span(cls="dot", aria_hidden="true"), Span("Unsaved changes"), cls="save-state is-dirty-note"
            ),
            Span("Kiosks showing this panel reload when you save.", cls="save-hint")
            if not error_count
            else "",
            Button(Icon("save"), Span("Save layout"), type="submit", cls="btn btn-primary js-save"),
            cls="save-bar",
        )
        if editable
        else ""
    )
    head: list[Any] = []
    if issues:
        head.append(
            Notice(
                Span("This layout has problems. ", cls="notice-strong"),
                "Kiosks show the affected controls disabled until they are fixed."
                if any(i.is_error for i in issues)
                else "Kiosks keep working; fix these when you can.",
                IssueList(list(issues)),
                tone="warn",
                cls="layout-issues",
            )
        )
    if notice:
        head.append(Notice(notice, tone="warn", cls="layout-issues"))
    return Form(
        Div(*head, cls="layout-head-notes") if head else "",
        Fieldset(Div(*sections, cls="layout-sections"), disabled=not editable, cls="plain-fieldset"),
        footer,
        id=EDITOR_ID,
        cls="layout-editor" + (" is-dirty" if dirty else ""),
        hx_post=url,
        hx_target="this",
        hx_swap="outerHTML",
        hx_sync="this:queue last",
        hx_disabled_elt="find .js-save",
        hx_disinherit="*",
        data_dirty_track=True if editable else None,
    )
