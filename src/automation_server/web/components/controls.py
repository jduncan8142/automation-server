"""Panel control components (mockup A "Glass"): scene tiles, volume cards, channel strips, status
chips and the panel model block.

Markup contracts read by the kiosk scripts (``static/js/panel.js`` and friends):

- **Scene tiles** (:func:`SceneTiles`): ``button.tile[data-tile][data-control][data-option]`` inside
  ``.tiles[data-count]``; ``data-hold="800"`` for ``confirm = "hold"`` options (``tiles.js`` draws
  the hold ring through ``--hold``). State classes ``is-active``/``is-assumed``/``is-pending``/
  ``is-error``/``is-unavailable``; the state line is ``[data-tile-state]`` (``data-idle`` holds the
  idle text, e.g. "Press and hold"). Only the placement's looks are rendered
  (:meth:`~automation_server.core.model.Placement.shown_options`; hidden labels and keys never reach
  the page or the model: states are rendered as the placement's view, ``core.looks.panel_view``, so a
  hidden live look is ``value: null, other: true`` and a look note names only shown looks). When the
  active look is not one of them, the group's ``[data-other-look]`` note ("Another look is active") is
  shown and no tile is active. The ``[data-look-note]`` note shows the state's message
  (:func:`look_note`): "Previous look still running: …", "Several looks running: …", "Look applied,
  but these could not be stopped: …", "Not confirmed by …". A tile whose look runs next to another one
  (a mixed ERROR, ``mixed`` in the state) is shown active with ``is-mixed`` and "Active, another look
  still on". A placement whose look filter shows no existing look (fail closed) renders a
  ``[data-needs-looks]`` "Needs setup" note and no tiles. ``data-reapply="true"``
  on the group (and ``reapply`` in the model) means a repeat tap on the active tile re-applies the look
  (every command driver has ``idempotent_recall``); otherwise it only nudges.
- **Faders** are the shared custom slider (``web.components.slider.Slider``: ``role="slider"``,
  relative drag, keyboard, never a native range input) with the viewer's *effective* cap
  (``min(placement.max_level, hard_max)``). ``panel.js`` listens for ``slider:input`` and pushes
  server values with ``slider:update``.
- **Level cards** (:func:`VolumeCard`, :func:`ChannelStrip`, :func:`LevelCard`):
  ``[data-level-card][data-control][data-mute]`` with an ``[data-assumed]`` marker, an
  ``[data-offline-note]`` ("Sound offline" / "Needs setup", shown by CSS while the card is
  ``is-unavailable``) and a paired :func:`MuteButton` (``button[data-mute][data-control]``,
  ``aria-pressed``).
- **The model** names devices (name, group) but never their driver kinds, marks command-only levels
  (``feedback: false``: no read-back binding, so the panel makes the fader operable from 0), and
  shows a broken control's error as "Needs setup" instead of its technical reason.
- **The panel model** (:func:`PanelModel`) is a ``<script type="application/json" id="panel-model">``
  data block (never executed; ``<``, ``>`` and ``&`` are escaped so no value can end the element).

Nothing here emits a ``style=`` attribute: positions travel as ``data-*`` numbers (CSP
``style-src 'self'``).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from fasthtml.common import H2, H3, Article, Button, Div, NotStr, P, Script, Section, Span
from fasthtml.svg import Circle, Svg

from automation_server.core.looks import panel_view
from automation_server.core.mapping import clamp01, x32_db_to_float
from automation_server.core.model import (
    ConfirmMode,
    Control,
    ControlKind,
    Device,
    DisplayLaw,
    LookFilter,
    Option,
    Panel,
    Placement,
    SiteConfig,
)
from automation_server.core.model import (
    Section as PanelSection,
)
from automation_server.core.state import LIVE_STATUSES, ControlState, Status
from automation_server.drivers.base import DeviceHealth, Health
from automation_server.web.components.icons import Icon
from automation_server.web.components.layout import Chip
from automation_server.web.components.primitives import HEALTH_PRESENTATION, LockChip
from automation_server.web.components.slider import (
    DEFAULT_DB_TICKS,
    Readout,
    Slider,
    cap_label,
)
from automation_server.web.components.slider import (
    MuteButton as SliderMuteButton,
)

__all__ = [
    "HOLD_MS",
    "MIXED_TILE_TEXT",
    "NEEDS_LOOKS_TEXT",
    "OTHER_LOOK_TEXT",
    "TAKES_COMMANDS",
    "ChannelStrip",
    "EmptyPanel",
    "Fader",
    "LevelCard",
    "MuteButton",
    "OfflineBanner",
    "PanelModel",
    "PlacedControl",
    "SceneTiles",
    "SleepOverlay",
    "Tile",
    "VolumeCard",
    "cap_health",
    "command_peers",
    "control_group",
    "control_icon",
    "device_chips",
    "dom_id",
    "effective_cap",
    "feedback_only_devices",
    "feedback_only_ids",
    "group_icon",
    "is_sound",
    "json_block",
    "json_data",
    "look_note",
    "offline_label",
    "other_look_active",
    "panel_device_ids",
    "panel_model",
    "placed_controls",
    "resend_disabled",
    "takes_commands",
    "target_caption",
    "tile_state",
    "worst_health",
]

HOLD_MS: Final = 800
"""Hold-to-confirm duration for ``confirm = "hold"`` options (architecture §11.2)."""

_UNKNOWN_STATE: Final = ControlState()

# --------------------------------------------------------------------------- placed controls


@dataclass(frozen=True, slots=True)
class PlacedControl:
    """A placement resolved against the site: the control, its paired mute and what the viewer sees."""

    placement: Placement
    control: Control
    mute: Control | None
    label: str
    cap: float | None
    """Effective level cap for a panel viewer (``None`` = no cap below 1.0)."""


def effective_cap(control: Control, placement: Placement) -> float | None:
    """``min(placement.max_level, hard_max)``, or None when that is 1.0 (no cap)."""
    cap = control.params.hard_max
    if placement.max_level is not None:
        cap = min(cap, placement.max_level)
    return None if cap >= 1.0 else clamp01(cap)


def placed_controls(site: SiteConfig, panel: Panel, section: PanelSection) -> list[PlacedControl]:
    """The section's placements in order, resolved; dangling references are skipped (they are
    reported by validation, never rendered)."""
    controls = site.controls_by_id()
    items: list[PlacedControl] = []
    for placement in panel.section(section):
        control = controls.get(placement.control)
        if control is None:
            continue
        paired = controls.get(placement.mute) if placement.mute else None
        mute = paired if paired is not None and paired.kind is ControlKind.MUTE else None
        items.append(
            PlacedControl(
                placement=placement,
                control=control,
                mute=mute,
                label=placement.label_override or control.label,
                cap=effective_cap(control, placement) if control.kind is ControlKind.LEVEL else None,
            )
        )
    return items


def is_sound(item: PlacedControl) -> bool:
    """Rendered as a channel strip on the advanced page: dB faders, faders with a paired mute and lone
    mutes (the rest are scene tiles and level cards). Also the tab of a control whose devices carry no
    group: "Sound" when True, else "Lights"."""
    control = item.control
    if control.kind is ControlKind.MUTE or item.mute is not None:
        return True
    return control.kind is ControlKind.LEVEL and control.params.display is DisplayLaw.X32_DB


def panel_device_ids(site: SiteConfig, panel: Panel) -> list[str]:
    """Devices bound to any control this panel places (both sections), in site order."""
    controls = site.controls_by_id()
    used: set[str] = set()
    for control_id in panel.control_ids():
        control = controls.get(control_id)
        if control is not None:
            used |= control.device_ids()
    return [d.id for d in site.devices if d.id in used]


def worst_health(statuses: Iterable[Health]) -> Health:
    """The status a group chip shows: the worst live one (disabled devices only count when every
    device of the group is disabled)."""
    values = list(statuses)
    if not values:
        return Health.UNKNOWN
    live = [s for s in values if s is not Health.DISABLED] or values
    return max(live, key=lambda s: s.severity)


def cap_health(status: Health) -> Health:
    """A feedback-only device's status as its group chip counts it: never worse than DEGRADED."""
    return Health.DEGRADED if status.severity > Health.DEGRADED.severity else status


def feedback_only_devices(site: SiteConfig, devices: Sequence[Device]) -> tuple[str, ...]:
    """Devices of one chip group whose loss only means "no feedback": they send no command for any
    control, or another member borrows its health from them (``health_from``, e.g. ``qlc_osc`` from
    ``qlc_ws``). The chip counts them at most DEGRADED, so "Lights Offline" never shows while the
    lighting still takes commands (Wave 4 F10; ``panel.js`` mirrors it via ``data-capped``)."""
    senders = {b.device for control in site.controls for _, b in control.iter_bindings() if b.sends}
    ids = {d.id for d in devices}
    borrowed = {
        source
        for d in devices
        if isinstance(source := d.config.get("health_from"), str) and source in ids and source != d.id
    }
    return tuple(d.id for d in devices if d.id not in senders or d.id in borrowed)


def device_chips(
    site: SiteConfig, health: Mapping[str, DeviceHealth], device_ids: Sequence[str] | None = None
) -> list[Chip]:
    """One header chip per device group (``Device.group``), in first-appearance order. Feedback-only
    members (:func:`feedback_only_devices`) count at most DEGRADED."""
    allowed = set(device_ids) if device_ids is not None else None
    groups: dict[str, list[Device]] = {}
    for device in site.devices:
        if device.group and (allowed is None or device.id in allowed):
            groups.setdefault(device.group, []).append(device)
    chips = []
    for label, devices in groups.items():
        capped = feedback_only_devices(site, devices)
        if len(capped) == len(devices):
            capped = ()  # a group with no command device at all reports as it is
        statuses = []
        for d in devices:
            status = health.get(d.id, DeviceHealth(Health.UNKNOWN)).status
            statuses.append(cap_health(status) if d.id in capped else status)
        chips.append(
            Chip(
                label=label,
                status=worst_health(statuses),
                devices=tuple(d.id for d in devices),
                capped=capped,
            )
        )
    return chips


def feedback_only_ids(site: SiteConfig, device_ids: Sequence[str] | None = None) -> frozenset[str]:
    """Devices (of ``device_ids``, else the whole site) that send no command at all: no binding of
    theirs, anywhere in the site, has role ``both`` or ``command``. Unlike the chip's ``capped`` set
    (:func:`feedback_only_devices`) a ``health_from`` source that also takes commands is not one."""
    senders = {b.device for control in site.controls for _, b in control.iter_bindings() if b.sends}
    allowed = set(device_ids) if device_ids is not None else None
    return frozenset(
        d.id for d in site.devices if d.id not in senders and (allowed is None or d.id in allowed)
    )


def command_peers(site: SiteConfig, device_ids: Sequence[str] | None = None) -> dict[str, tuple[str, ...]]:
    """Each feedback-only device (:func:`feedback_only_ids`) with the devices that carry the commands
    of the controls it reads back (site order; only devices of ``device_ids`` when given). While one
    of them takes commands (:func:`takes_commands`), the device going offline only loses the
    read-back (``advanced.device_warning``; ``panel.js`` checks the peers' live health)."""
    feedback = feedback_only_ids(site, device_ids)
    allowed = set(device_ids) if device_ids is not None else None
    found: dict[str, set[str]] = {d: set() for d in feedback}
    for control in site.controls:
        bindings = [b for _, b in control.iter_bindings()]
        senders = {b.device for b in bindings if b.sends}
        for binding in bindings:
            if binding.reads and binding.device in found:
                found[binding.device] |= senders
    return {
        device: tuple(d.id for d in site.devices if d.id in peers and (allowed is None or d.id in allowed))
        for device, peers in ((d.id, found[d.id]) for d in site.devices if d.id in found)
    }


TAKES_COMMANDS: Final = frozenset({Health.ONLINE, Health.DEGRADED, Health.UNKNOWN})
"""Device health under which commands are still sent (not offline, disabled or in error;
``core.controls.DOWN`` is the complement). ``panel.js`` mirrors it."""


def takes_commands(site: SiteConfig, device_id: str, health: Mapping[str, DeviceHealth]) -> bool:
    """The device is enabled and its live health still takes commands (:data:`TAKES_COMMANDS`)."""
    device = site.device(device_id)
    if device is None or not device.enabled:
        return False
    return health.get(device_id, DeviceHealth(Health.UNKNOWN)).status in TAKES_COMMANDS


def control_group(site: SiteConfig, control: Control) -> str | None:
    """The device group a control belongs to ("Lights", "Sound"): the ``Device.group`` of its first
    command device that has one; None when none of its command devices has a group."""
    for _, binding in control.iter_bindings():
        if binding.sends:
            device = site.device(binding.device)
            if device is not None and device.group:
                return device.group
    return None


_GROUP_ICONS: Final[tuple[tuple[tuple[str, ...], str], ...]] = (
    (("light", "dimmer", "stage"), "lightbulb"),
    (("sound", "audio", "mixer", "speaker"), "sliders-vertical"),
    (("video", "screen", "display", "tv"), "tv"),
    (("projector", "projection"), "projector"),
)


def group_icon(group: str | None, fallback: str = "sliders-horizontal") -> str:
    """An icon for a device group, guessed from its name ("Lights" → lightbulb, "Sound" → sliders);
    ``fallback`` for anything else."""
    words = (group or "").lower()
    for keys, icon in _GROUP_ICONS:
        if any(k in words for k in keys):
            return icon
    return fallback


def offline_label(site: SiteConfig, control: Control) -> str:
    """ "Lights offline": the group of the control's first command device, else its label."""
    return f"{control_group(site, control) or control.label} offline"


# --------------------------------------------------------------------------- captions & icons
_TARGETS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"^/main/st(?:/|$)"), "Main stereo"),
    (re.compile(r"^/main/m(?:/|$)"), "Main mono"),
    (re.compile(r"^/dca/(\d+)(?:/|$)"), "DCA {n}"),
    (re.compile(r"^/mtx/(\d+)(?:/|$)"), "Matrix {n}"),
    (re.compile(r"^/bus/(\d+)(?:/|$)"), "Bus {n}"),
    (re.compile(r"^/ch/(\d+)(?:/|$)"), "Channel {n}"),
    (re.compile(r"^/auxin/(\d+)(?:/|$)"), "Aux in {n}"),
    (re.compile(r"^/fxrtn/(\d+)(?:/|$)"), "FX return {n}"),
)


def target_caption(control: Control) -> str | None:
    """A short caption naming what a fader drives ("Main stereo", "DCA 1", "Matrix 1"), read from
    the address of its first command binding when it follows the common mixer path scheme; None
    otherwise (the caption is simply left out)."""
    for _, binding in control.iter_bindings():
        if not binding.sends:
            continue
        for pattern, text in _TARGETS:
            match = pattern.match(binding.address)
            if match:
                return text.format(n=int(match.group(1))) if match.groups() else text
        return None
    return None


_ICON_WORDS: Final[tuple[tuple[tuple[str, ...], str], ...]] = (
    (("mic", "vocal", "speech"), "mic"),
    (("music", "playback", "track", "bgm"), "music"),
    (("lobby", "zone", "speaker", "foyer", "hall"), "speaker"),
    (("bright", "master", "dimmer", "light"), "sun"),
    (("headphone", "monitor"), "headphones"),
    (("volume", "main", "program", "room"), "volume-2"),
)


def control_icon(control: Control, fallback: str | None = None) -> str:
    """The control's own icon, else one guessed from its label/id, else ``fallback`` or a default
    by kind."""
    if control.icon:
        return control.icon
    words = f"{control.label} {control.id}".lower()
    for keys, icon in _ICON_WORDS:
        if any(k in words for k in keys):
            return icon
    if fallback:
        return fallback
    return {
        ControlKind.SCENE_GROUP: "lightbulb",
        ControlKind.LEVEL: "sliders-vertical",
        ControlKind.MUTE: "volume-x",
    }[control.kind]


def dom_id(prefix: str, control_id: str) -> str:
    """A stable element id from a control id (``room.mics.mute`` → ``ro-room-mics-mute``)."""
    return f"{prefix}-{re.sub(r'[^a-z0-9-]', '-', control_id)}"


# --------------------------------------------------------------------------- scene tiles
def tile_state(option: Option, state: ControlState, *, available: bool, broken: bool) -> tuple[str, str]:
    """``(state class, state text)`` of one tile for the current control state (mirrors tiles.js)."""
    if broken:
        return "is-unavailable", "Needs setup"
    if not available:
        return "is-unavailable", ""
    if state.value == option.key:
        match state.status:
            case Status.PENDING:
                return "is-pending", "Sending…"
            case Status.ERROR if state.mixed:  # it runs, next to another look
                return "is-active is-mixed", MIXED_TILE_TEXT
            case Status.ERROR:
                return "is-error", "Not confirmed"
            case Status.ASSUMED:
                return "is-active is-assumed", "Active"
            case _:
                return "is-active", "Active"
    return "", "Press and hold" if option.confirm is ConfirmMode.HOLD else ""


def look_note(state: ControlState, *, available: bool, broken: bool) -> str:
    """The scene group's message line ("" when hidden; mirrors ``lookNote`` in tiles.js): the error
    of an ERROR state, or the warning of a command that was sent but not completely."""
    if broken or not available or not state.error:
        return ""
    return state.error


OTHER_LOOK_TEXT: Final = "Another look is active"
"""The scene group note when the active look is one this placement does not show (mirrors tiles.js)."""
MIXED_TILE_TEXT: Final = "Active, another look still on"
"""The state line of a tile whose look runs next to another one (a mixed ERROR; mirrors tiles.js)."""
NEEDS_LOOKS_TEXT: Final = "Needs setup: no look is chosen for this page"
"""Shown instead of the tiles of a placement whose look filter fails closed (no existing look)."""


def other_look_active(shown: Iterable[str], state: ControlState, *, available: bool, broken: bool) -> bool:
    """True when the control's live look (PENDING/CONFIRMED/ASSUMED, or a mixed ERROR, where it runs)
    is outside ``shown``, the option keys this placement renders: the panel view's ``other`` sentinel,
    or a value that is no tile (mirrors ``otherLookActive`` in tiles.js). False without tiles."""
    keys = set(shown)
    if broken or not available or not keys:
        return False
    live = state.status in LIVE_STATUSES or state.mixed
    if not live:
        return False
    return state.other or (isinstance(state.value, str) and state.value not in keys)


def resend_disabled(
    shown: Iterable[str], state: ControlState, *, available: bool, broken: bool, reapply: bool
) -> bool:
    """True when a scene group's Re-send button on the advanced page is disabled (mirrors
    ``resendDisabled`` in panel.js; the admin dashboard has its own rule). ``state`` is the placement's
    view and ``shown`` the option keys it renders. A confirmed scene is never re-pulsed (a toggle would
    turn it off; Re-send fixes assumed ones) unless its drivers re-apply a look harmlessly (``reapply``),
    and the server refuses to re-send a look this placement does not show."""
    return (
        broken
        or not available
        or not isinstance(state.value, str)
        or (state.status is Status.CONFIRMED and not reapply)
        or state.other
        or state.value not in set(shown)
    )


def _hold_ring() -> Any:
    return Svg(
        Circle(cx="35", cy="35", r="33", pathLength="100"),
        viewBox="0 0 70 70",
        cls="hold-ring",
        aria_hidden="true",
        focusable="false",
    )


def Tile(
    control: Control,
    option: Option,
    state: ControlState | None,
    *,
    available: bool = True,
    broken: bool = False,
    unavailable_text: str = "Offline",
) -> Any:
    """One scene tile (a ``<button>``; see the module docstring for the markup contract)."""
    current = state or _UNKNOWN_STATE
    hold = option.confirm is ConfirmMode.HOLD
    cls, text = tile_state(option, current, available=available, broken=broken)
    if cls == "is-unavailable" and not text:
        text = unavailable_text
    pressed = current.value == option.key and current.status is not Status.ERROR and available
    return Button(
        Span(cls="hold-fill", aria_hidden="true") if hold else "",
        Span(
            Span(_hold_ring() if hold else "", Icon(option.icon or "circle"), cls="tile-icon"),
            Span(Icon("check"), cls="tile-badge", aria_hidden="true"),
            cls="tile-top",
        ),
        Span(
            Span(option.label, cls="tile-label"),
            Span(
                text,
                cls="tile-state",
                data_tile_state=True,
                data_idle="Press and hold" if hold else None,
            ),
            cls="tile-text",
        ),
        type="button",
        cls=" ".join(c for c in ("tile", cls) if c),
        aria_pressed="true" if pressed else "false",
        aria_disabled="true" if (broken or not available) else None,
        data_tile=True,
        data_control=control.id,
        data_option=option.key,
        data_hold=str(HOLD_MS) if hold else None,
    )


def SceneTiles(
    control: Control,
    state: ControlState | None,
    *,
    placement: Placement,
    label: str | None = None,
    available: bool | None = None,
    broken: bool = False,
    unavailable_text: str = "Offline",
    resend: bool = False,
    reapply: bool = False,
) -> Any:
    """A scene group: heading (with "Re-send" on the advanced page) and its tile grid of the looks
    ``placement`` shows, with the "Another look is active" note and the state's message line (each
    hidden unless it applies). ``state`` is the stored state: it is rendered as this placement's viewer
    may see it (``core.looks.panel_view``: a hidden look is neither named nor keyed). A placement whose
    filter shows no existing look renders a "Needs setup" note and no tiles. ``reapply``: the looks can
    be re-applied (see the module docstring)."""
    options = placement.shown_options(control)
    current = panel_view(control, state or _UNKNOWN_STATE, placement.option_filter(control))
    up = current.available if available is None else available
    needs_looks = placement.needs_looks(control)
    other = other_look_active((o.key for o in options), current, available=up, broken=broken)
    note = "" if needs_looks else look_note(current, available=up, broken=broken)
    heading_id = dom_id("h", control.id)
    head_tools: Any = ""
    if resend:
        head_tools = Button(
            Icon("refresh-cw"),
            Span("Re-send"),
            type="button",
            cls="btn btn-resend",
            data_resend=control.id,
            disabled=resend_disabled(
                (o.key for o in options), current, available=up, broken=broken, reapply=reapply
            ),
            title="Send the active scene to the lighting again (when it is not confirmed)",
        )
    return Section(
        Div(
            H2(label or placement.label_override or control.label, id=heading_id),
            P(Icon("alert-triangle"), Span(NEEDS_LOOKS_TEXT), cls="tiles-note is-warn", data_needs_looks=True)
            if needs_looks
            else "",
            P(
                Icon("info"),
                Span(OTHER_LOOK_TEXT),
                cls="tiles-note",
                role="status",
                data_other_look=True,
                hidden=not other,
            )
            if not needs_looks
            else "",
            P(
                Icon("info"),
                Span(note, data_look_note_text=True),
                cls="tiles-note is-warn",
                role="status",
                data_look_note=True,
                hidden=not note,
            )
            if not needs_looks
            else "",
            head_tools,
            cls="sec-head",
        ),
        Div(
            *(
                Tile(control, option, current, available=up, broken=broken, unavailable_text=unavailable_text)
                for option in options
            ),
            cls="tiles",
            role="group",
            aria_labelledby=heading_id,
            data_count=str(len(options)),
        ),
        cls="scenes",
        aria_labelledby=heading_id,
        data_scene_group=control.id,
        data_reapply="true" if reapply else None,
    )


# --------------------------------------------------------------------------- faders & mutes
def _ticks(control: Control, cap: float | None, *, public: bool) -> Sequence[float] | None:
    """Scale ticks: the default dB scale; on a public (main) card, none above the cap."""
    if control.params.display is not DisplayLaw.X32_DB:
        return None
    if public and cap is not None:
        return tuple(t for t in DEFAULT_DB_TICKS if x32_db_to_float(t) <= cap + 1e-9)
    return DEFAULT_DB_TICKS


def _level(state: ControlState) -> float | None:
    value = state.value
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return clamp01(float(value))


def Fader(
    control: Control,
    state: ControlState | None,
    *,
    placement: Placement,
    label: str | None = None,
    cap: float | None = None,
    readout_id: str | None = None,
    muted: bool = False,
    disabled: bool = False,
    public: bool = False,
    orientation: str = "vertical",
) -> Any:
    """The shared custom slider for a level control, with the viewer's effective cap."""
    current = state or _UNKNOWN_STATE
    shown_cap = cap if cap is not None else effective_cap(control, placement)
    return Slider(
        label=label or placement.label_override or control.label,
        value=_level(current),
        display=control.params.display,
        orientation="horizontal" if orientation == "horizontal" else "vertical",
        cap=shown_cap,
        step=control.params.step,
        control=control.id,
        readout_id=readout_id,
        ticks=_ticks(control, shown_cap, public=public),
        size="touch",
        muted=muted,
        disabled=disabled,
        id=dom_id("fader-h" if orientation == "horizontal" else "fader", control.id),
    )


def MuteButton(
    control: Control, state: ControlState | None, *, target: str | None = None, disabled: bool = False
) -> Any:
    """The paired mute ("Mute" / "MUTED"); panels always send ``set`` with the opposite state."""
    current = state or _UNKNOWN_STATE
    return SliderMuteButton(
        muted=current.value is True,
        target=target or control.label,
        control=control.id,
        disabled=disabled,
    )


def _unavailable_note(text: str) -> Any:
    """ "Sound offline" / "Needs setup" on a level card or strip; CSS shows it while the card is
    ``is-unavailable`` (panel.js toggles that class from the live state)."""
    return Span(Icon("wifi-off"), Span(text), cls="unavail-note", data_offline_note=True)


def _assumed(control_id: str, state: ControlState) -> Any:
    """The "Assumed" marker (one-way path: nothing can confirm the value) — or "Not confirmed"."""
    error = state.status is Status.ERROR
    return Span(
        "Not confirmed" if error else "Assumed",
        cls="assumed is-error" if error else "assumed",
        data_assumed=control_id,
        hidden=state.status not in (Status.ASSUMED, Status.ERROR),
        title="Last value sent; the device has not confirmed it",
    )


@dataclass(frozen=True, slots=True)
class _LevelParts:
    readout_id: str
    muted: bool
    available: bool
    level_state: ControlState
    mute_state: ControlState | None
    unavailable_text: str


def _parts(
    item: PlacedControl,
    states: Mapping[str, ControlState],
    broken: Mapping[str, str],
    site: SiteConfig | None = None,
) -> _LevelParts:
    level_state = states.get(item.control.id, _UNKNOWN_STATE)
    mute_state = states.get(item.mute.id, _UNKNOWN_STATE) if item.mute is not None else None
    available = level_state.available and item.control.id not in broken
    if item.control.id in broken:
        text = "Needs setup"
    elif site is not None:
        text = offline_label(site, item.control)
    else:
        text = "Offline"
    return _LevelParts(
        readout_id=dom_id("ro", item.control.id),
        muted=bool(mute_state is not None and mute_state.value is True),
        available=available,
        level_state=level_state,
        mute_state=mute_state,
        unavailable_text=text,
    )


def _card_classes(base: str, parts: _LevelParts) -> str:
    return " ".join(
        c for c in (base, "is-muted" if parts.muted else "", "" if parts.available else "is-unavailable") if c
    )


def _mute_for(item: PlacedControl, parts: _LevelParts, broken: Mapping[str, str]) -> Any:
    if item.mute is None:
        return ""
    mute_up = (parts.mute_state or _UNKNOWN_STATE).available and item.mute.id not in broken
    return MuteButton(item.mute, parts.mute_state, target=item.label, disabled=not mute_up)


def _fader_pair(item: PlacedControl, parts: _LevelParts, *, public: bool) -> tuple[Any, Any]:
    """The card's vertical fader and its horizontal twin for portrait panels (a container query in
    panel.css shows one of them). ``panel.js`` sends server values only to the fader on screen, so the
    hidden twin never writes the shared readout during a drag; a resize re-syncs the shown one."""

    def fader(orientation: str) -> Any:
        return Fader(
            item.control,
            parts.level_state,
            placement=item.placement,
            label=item.label,
            cap=item.cap,
            readout_id=parts.readout_id,
            muted=parts.muted,
            disabled=not parts.available,
            public=public,
            orientation=orientation,
        )

    return Div(fader("vertical"), cls="vol-slider"), Div(fader("horizontal"), cls="vol-slider-h")


def VolumeCard(
    item: PlacedControl,
    states: Mapping[str, ControlState],
    *,
    broken: Mapping[str, str],
    site: SiteConfig | None = None,
) -> Any:
    """The main page volume card: label, target caption, "Max 0 dB" lock chip, hero readout,
    vertical fader capped for the public, full-width paired mute."""
    control = item.control
    parts = _parts(item, states, broken, site)
    heading_id = dom_id("h", control.id)
    caption = target_caption(control)
    return Section(
        Div(
            Div(
                H2(item.label, cls="card-title", id=heading_id),
                Span(caption, cls="vol-src") if caption else "",
                cls="vol-row",
            ),
            Div(
                Readout(
                    _level(parts.level_state),
                    control.params.display,
                    id=parts.readout_id,
                    size="hero",
                    muted=parts.muted,
                ),
                Div(
                    LockChip(f"Max {cap_label(item.cap, control.params.display)}")
                    if item.cap is not None
                    else "",
                    _assumed(control.id, parts.level_state),
                    _unavailable_note(parts.unavailable_text),
                    cls="vol-meta",
                ),
                cls="vol-read",
            ),
            cls="vol-head",
        ),
        *_fader_pair(item, parts, public=True),
        _mute_for(item, parts, broken),
        cls=_card_classes("card volume-card", parts),
        aria_labelledby=heading_id,
        data_level_card=True,
        data_control=control.id,
        data_mute=item.mute.id if item.mute is not None else None,
    )


def LevelCard(
    item: PlacedControl,
    states: Mapping[str, ControlState],
    *,
    broken: Mapping[str, str],
    site: SiteConfig | None = None,
) -> Any:
    """A fader card without the public treatment (advanced Lights tab: brightness, Grand Master)."""
    control = item.control
    parts = _parts(item, states, broken, site)
    heading_id = dom_id("h", control.id)
    caption = target_caption(control)
    return Section(
        Div(
            Div(
                H2(item.label, cls="card-title", id=heading_id),
                Span(caption, cls="vol-src") if caption else "",
                cls="vol-row",
            ),
            Div(
                Readout(
                    _level(parts.level_state),
                    control.params.display,
                    id=parts.readout_id,
                    size="lg",
                    muted=parts.muted,
                ),
                Div(
                    _assumed(control.id, parts.level_state),
                    _unavailable_note(parts.unavailable_text),
                    cls="vol-meta",
                ),
                cls="vol-read",
            ),
            cls="vol-head",
        ),
        *_fader_pair(item, parts, public=False),
        _mute_for(item, parts, broken),
        cls=_card_classes("card volume-card level-card", parts),
        aria_labelledby=heading_id,
        data_level_card=True,
        data_control=control.id,
        data_mute=item.mute.id if item.mute is not None else None,
    )


def ChannelStrip(
    item: PlacedControl,
    states: Mapping[str, ControlState],
    *,
    broken: Mapping[str, str],
    site: SiteConfig | None = None,
) -> Any:
    """An advanced Sound strip: icon, name, target caption, readout, "Assumed" marker, fader, mute.

    A lone mute placement (no fader) renders as a strip with just the mute button."""
    control = item.control
    heading_id = dom_id("h", control.id)
    caption = target_caption(control)
    head = Div(
        Span(Icon(control_icon(control)), cls="strip-icon", aria_hidden="true"),
        Div(
            H3(item.label, cls="strip-name", id=heading_id),
            Span(caption, cls="strip-sub") if caption else "",
            cls="strip-title",
        ),
        cls="strip-head",
    )
    if control.kind is ControlKind.MUTE:
        state = states.get(control.id, _UNKNOWN_STATE)
        up = state.available and control.id not in broken
        note = offline_label(site, control) if site is not None else "Offline"
        if control.id in broken:
            note = "Needs setup"
        return Article(
            head,
            Div(_unavailable_note(note), cls="strip-spacer"),
            MuteButton(control, state, target=item.label, disabled=not up),
            cls="card strip strip-mute-only" + ("" if up else " is-unavailable"),
            aria_labelledby=heading_id,
            data_level_card=True,
            data_control=control.id,
            data_mute=control.id,
        )
    parts = _parts(item, states, broken, site)
    return Article(
        head,
        Div(
            Readout(
                _level(parts.level_state),
                control.params.display,
                id=parts.readout_id,
                size="lg",
                muted=parts.muted,
            ),
            _assumed(control.id, parts.level_state),
            _unavailable_note(parts.unavailable_text),
            cls="strip-read",
        ),
        Div(
            Fader(
                control,
                parts.level_state,
                placement=item.placement,
                label=item.label,
                cap=item.cap,
                readout_id=parts.readout_id,
                muted=parts.muted,
                disabled=not parts.available,
            ),
            cls="strip-slider",
        ),
        _mute_for(item, parts, broken),
        cls=_card_classes("card strip", parts),
        aria_labelledby=heading_id,
        data_level_card=True,
        data_control=control.id,
        data_mute=item.mute.id if item.mute is not None else None,
    )


# --------------------------------------------------------------------------- the panel model
def _state_dict(state: ControlState, *, broken: bool = False) -> dict[str, Any]:
    """One state of the panel model; scene groups are passed as the placement's view
    (``core.looks.panel_view``), so ``other``/``mixed`` mirror the live protocol's fields."""
    return {
        "value": state.value,
        "status": state.status.value,
        "available": state.available,
        "seq": state.seq,
        # a broken control's reason can name addresses or carry driver text: panels say "Needs setup"
        "error": "Needs setup" if broken and state.error else state.error,
        "other": state.other,
        "mixed": state.mixed,
    }


def _viewer_state(
    control_id: str,
    states: Mapping[str, ControlState],
    shown: Mapping[str, tuple[Control, LookFilter]],
) -> ControlState:
    """The state of ``control_id`` as this page's viewer may see it (``shown``: the look filter of each
    scene group placed here)."""
    state = states.get(control_id, _UNKNOWN_STATE)
    if control_id not in shown:
        return state
    control, keys = shown[control_id]
    return panel_view(control, state, keys)


def _control_entry(
    site: SiteConfig,
    control: Control,
    broken: Mapping[str, str],
    placement: Placement | None = None,
    reapply: Collection[str] = (),
) -> dict[str, Any]:
    """One ``controls`` entry of the panel model; a scene group lists only the looks ``placement``
    shows (every look without one) and says whether a repeat tap re-applies the look (``reapply``)."""
    entry: dict[str, Any] = {
        "kind": control.kind.value,
        "label": control.label,
        "icon": control_icon(control),
        "offline": offline_label(site, control),
        "broken": control.id in broken,
    }
    if control.kind is ControlKind.SCENE_GROUP:
        entry["options"] = [
            {"key": o.key, "label": o.label, "icon": o.icon, "confirm": o.confirm.value}
            for o in (placement.shown_options(control) if placement is not None else control.options)
        ]
        entry["reapply"] = control.id in reapply
    elif control.kind is ControlKind.LEVEL:
        entry["display"] = control.params.display.value
        entry["step"] = control.params.step
        entry["hard_max"] = control.params.hard_max
        # command-only levels (no read-back binding) can never learn a value from a device: the panel
        # makes their fader operable from 0 instead of waiting for a first value forever
        entry["feedback"] = any(binding.reads for _, binding in control.iter_bindings())
    return entry


def panel_model(
    *,
    site: SiteConfig,
    panel: Panel,
    section: PanelSection,
    items: Sequence[PlacedControl],
    states: Mapping[str, ControlState],
    health: Mapping[str, DeviceHealth],
    broken: Mapping[str, str],
    build: str,
    now_ms: int,
    dim_after_s: int,
    idle_return_s: int,
    pin_length: int,
    elevation: Mapping[str, Any],
    skip_pin: bool,
    modules: Mapping[str, str],
    sprite: str,
    reapply: Collection[str] = (),
) -> dict[str, Any]:
    """Everything ``panel.js`` needs, as plain JSON-able data (see :func:`PanelModel`). ``reapply``:
    the scene groups whose looks can be re-applied (``ControlService.reapply_controls``)."""
    controls: dict[str, Any] = {}
    placements = []
    shown: dict[str, tuple[Control, LookFilter]] = {}
    for item in items:
        if item.control.kind is ControlKind.SCENE_GROUP:
            shown[item.control.id] = (item.control, item.placement.option_filter(item.control))
        controls[item.control.id] = _control_entry(site, item.control, broken, item.placement, reapply)
        if item.mute is not None:
            controls[item.mute.id] = _control_entry(site, item.mute, broken)
        placements.append(
            {
                "control": item.control.id,
                "label": item.label,
                "cap": item.cap,
                "mute": item.mute.id if item.mute is not None else None,
            }
        )
    device_ids = panel_device_ids(site, panel)
    # names only: driver kinds and addresses are not for a public surface (the Panel tab of the
    # advanced page renders its own details server-side)
    # command_peers: for a device that only reads state back, the devices that carry the commands
    # of what it reads; panel.js words its "offline" warning from their live health
    peers = command_peers(site, device_ids)
    devices = {
        d.id: {"name": d.name, "group": d.group, "command_peers": list(peers.get(d.id, ()))}
        for d in site.devices
        if d.id in set(device_ids)
    }
    return {
        "slug": panel.slug,
        "name": panel.name,
        "section": section.value,
        "build": build,
        "now": now_ms,
        "theme": panel.theme.value,
        "urls": {
            "ws": f"/ws/panel/{panel.slug}",
            "main": f"/panel/{panel.slug}",
            "advanced": f"/panel/{panel.slug}/advanced",
            "pin": f"/panel/{panel.slug}/pin",
            "lock": f"/panel/{panel.slug}/lock",
            "resync": f"/panel/{panel.slug}/resync",
            "kiosk": "/kiosk",
        },
        "settings": {"dim_after_s": int(dim_after_s), "idle_return_s": int(idle_return_s)},
        "pin": {"length": int(pin_length)},
        "elevation": dict(elevation),
        "skip_pin": skip_pin,
        "controls": controls,
        "placements": placements,
        "devices": devices,
        # scene groups as this section's placement shows them: a hidden look is neither named nor keyed
        "state": {
            cid: _state_dict(_viewer_state(cid, states, shown), broken=cid in broken) for cid in controls
        },
        "health": {did: health.get(did, DeviceHealth(Health.UNKNOWN)).status.value for did in device_ids},
        "healthRank": {h.value: h.severity for h in Health},  # the one ranking (Health.severity)
        "presentation": {
            status.value: {"tone": shown.tone, "icon": shown.icon, "word": shown.word}
            for status, shown in HEALTH_PRESENTATION.items()
        },
        "modules": dict(modules),
        "sprite": sprite,
    }


_JSON_ESCAPES: Final = str.maketrans({"<": "\\u003c", ">": "\\u003e", "&": "\\u0026"})


def json_data(model: Mapping[str, Any]) -> str:
    """JSON safe inside a ``<script type="application/json">`` element: ASCII only (so U+2028/2029
    are escaped too) and ``<``, ``>``, ``&`` as ``\\u`` escapes (no ``</script>``, no ``<!--``)."""
    text = json.dumps(model, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return text.translate(_JSON_ESCAPES)


def json_block(data: Mapping[str, Any], *, id: str) -> Any:
    """A non-executable ``<script type="application/json">`` data block (CSP-safe; :func:`json_data`)."""
    return Script(NotStr(json_data(data)), type="application/json", id=id)


def PanelModel(model: Mapping[str, Any]) -> Any:
    """``<script type="application/json" id="panel-model">`` data block (not executed)."""
    return json_block(model, id="panel-model")


def EmptyPanel(name: str) -> Any:
    """Shown when a panel places nothing (yet)."""
    return Div(
        Span(Icon("panels-top-left"), cls="empty-icon", aria_hidden="true"),
        P("Nothing to control here yet", cls="empty-title"),
        P(f"An administrator can add controls to {name} in Admin → Panels.", cls="empty-text"),
        cls="empty panel-empty",
    )


# --------------------------------------------------------------------------- overlays
def OfflineBanner() -> Any:
    """ "Reconnecting to control server…": shown by CSS 1.5 s after ``<html data-conn="offline">``
    (set by ``live.js``); the controls dim and stop taking taps meanwhile."""
    return Div(
        Span(cls="offline-spinner", aria_hidden="true"),
        Span("Reconnecting to control server…"),
        cls="offline-banner surface-kiosk",
        role="status",
        data_offline_banner=True,
    )


def SleepOverlay() -> Any:
    """The dim/sleep overlay (``idle.js``): a drifting clock; the waking tap is swallowed."""
    return Div(
        Div(
            Span(cls="sleep-clock tnum", data_clock=True),
            Span("Tap anywhere to wake", cls="sleep-hint"),
            cls="sleep-drift",
            data_sleep_drift=True,
        ),
        cls="sleep-overlay",
        hidden=True,
        aria_hidden="true",
        data_sleep=True,
    )
