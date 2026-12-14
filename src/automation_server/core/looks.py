"""Scene-group look notes and per-viewer state views (issue #13; architecture §7.3).

A scene group's mixed-look message is kept **structured** in the service
(:class:`~automation_server.core.state.LookNote`: what it is about plus the option keys it names) next
to the full text in ``ControlState.error``. Admin, dashboard, API and audit get the full text. A panel
gets the message worded for the looks *its placement* shows (:func:`note_text` with ``shown``): a hidden
look is never named, it becomes a generic word ("another look"), and when no named look is shown the
message is the generic sentence:

=====================  ===============================================  ==============================
issue                  full text                                        nothing named is shown
=====================  ===============================================  ==============================
``PREVIOUS_RUNNING``   Previous look still running: <labels>            Previous look still running
``SEVERAL_RUNNING``    Several looks running: <labels>                  Several looks running
``UNSTOPPED``          Look applied, but these could not be stopped:    Look applied, but another look
                       <labels>                                         could not be stopped
=====================  ===============================================  ==============================

:func:`panel_view` builds the state one panel viewer receives (HTML, panel-model JSON, socket
snapshot and ``state`` pushes): a live value outside ``shown`` becomes ``value=None`` with
``other=True`` (the protocol's "another look" sentinel, ``live.protocol``), and a look note is worded
for ``shown``. ``shown`` is the option filter of the placement the viewer operates
(:meth:`~automation_server.core.model.Placement.option_filter`; None = every look, an empty set = a
fail-closed placement that shows none). Server logic never uses a view: no-op and re-apply decisions
keep using the real stored value.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import replace
from typing import Final

from automation_server.core.model import Control, ControlKind
from automation_server.core.state import ControlState, LookIssue, LookNote

__all__ = [
    "ANOTHER_LOOK",
    "NOTE_HEADS",
    "OTHER_LOOKS",
    "look_labels",
    "note_text",
    "panel_view",
]

NOTE_HEADS: Final[dict[LookIssue, tuple[str, str]]] = {
    LookIssue.PREVIOUS_RUNNING: ("Previous look still running: {}", "Previous look still running"),
    LookIssue.SEVERAL_RUNNING: ("Several looks running: {}", "Several looks running"),
    LookIssue.UNSTOPPED: (
        "Look applied, but these could not be stopped: {}",
        "Look applied, but another look could not be stopped",
    ),
}
"""Per issue: the sentence naming looks, and the generic one for a viewer that may name none."""
ANOTHER_LOOK: Final = "another look"
OTHER_LOOKS: Final = "other looks"
_MAX_TEXT: Final = 200


def look_labels(control: Control, keys: Sequence[str]) -> list[str]:
    """Labels of ``keys`` (a key that is no option is named as itself), without repeats."""
    return list(
        dict.fromkeys(option.label if (option := control.option(key)) is not None else key for key in keys)
    )


def note_text(control: Control, note: LookNote, shown: Collection[str] | None = None) -> str:
    """The message of ``note``: every look named (``shown`` None), or only the looks in ``shown`` and a
    generic word for the rest (module docstring)."""
    named_head, generic = NOTE_HEADS[note.issue]
    keys = list(dict.fromkeys(note.keys))
    if shown is None:
        visible, hidden = keys, 0
    else:
        visible = [k for k in keys if k in shown]
        hidden = len(keys) - len(visible)
    if visible:
        names = look_labels(control, visible)
        if hidden:
            names.append(ANOTHER_LOOK if hidden == 1 else OTHER_LOOKS)
        text = named_head.format(", ".join(names))
    else:
        text = generic
    if note.extra:
        text = f"{text}. {note.extra}"
    return text[:_MAX_TEXT]


def panel_view(control: Control | None, state: ControlState, shown: Collection[str] | None) -> ControlState:
    """``state`` as a panel viewer whose placement shows ``shown`` may see it (module docstring); a
    copy when anything changed. The ``note`` stays on the view (``ControlState.mixed`` reads it); it is
    never serialized."""
    if control is None or control.kind is not ControlKind.SCENE_GROUP:
        return state
    value, other, error = state.value, False, state.error
    if shown is not None and isinstance(value, str) and value not in shown:
        value, other = None, True
    if state.note is not None:
        error = note_text(control, state.note, shown)
    if (value, other, error) == (state.value, state.other, state.error):
        return state
    return replace(state, value=value, other=other, error=error)
