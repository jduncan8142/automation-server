"""The site configuration model: devices, controls, options, bindings, panels and placements.

This is **the** central contract (architecture §6). Seed import builds a :class:`SiteConfig`,
``Repo.load_site()`` returns one, ``ControlService`` runs from one and the UI renders from one.

Validation here is *structural* and is guaranteed for every instance:

- ids, keys and slugs are well-formed and unique;
- every reference the database protects with a foreign key resolves (binding → device,
  placement → control, placement mute → control);
- numeric ranges hold (``max_level``, ``hard_max``, binding ``min``/``max`` in 0..1);
- device secrets are *references* only, and device ``config`` holds no inline secret
  (:func:`looks_secret`).

Anything that should *degrade* instead of failing to load is **not** raised here, because a
``ValidationError`` from ``Repo.load_site()`` would keep every wall panel down (architecture §4.5).
That covers references the database cannot protect (``reassert_on`` → device lives in a JSON
column), wrong control shapes, a mute pairing that points at a non-mute control, unsupported
capabilities, bad device addresses and disabled devices. :meth:`SiteConfig.shape_issues` reports the
data-only problems as :class:`~automation_server.core.issues.Issue` objects and ``core.validate``
adds the driver-level ones; a control with an error is marked broken at runtime, while seed import
refuses the file up front.

All models are frozen; build modified copies with ``model_copy(update=...)``.
"""

from __future__ import annotations

import enum
import ipaddress
import itertools
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from automation_server.core.issues import Issue, Severity

__all__ = [
    "CONTROL_ID_RE",
    "DEVICE_ID_RE",
    "ENV_SECRET_PREFIX",
    "EVERY_LOOK",
    "NO_LOOK",
    "OPTION_KEY_RE",
    "RESERVED_SECRET_NAMES",
    "SLUG_RE",
    "ActorType",
    "Binding",
    "BindingRole",
    "CommandCode",
    "CommandOp",
    "ConfirmMode",
    "Control",
    "ControlId",
    "ControlKind",
    "ControlParams",
    "Device",
    "DeviceId",
    "DisplayLaw",
    "LookFilter",
    "Option",
    "OptionKey",
    "Panel",
    "PanelAuthMode",
    "PanelSlug",
    "Placement",
    "Section",
    "SiteConfig",
    "Theme",
    "find_inline_secrets",
    "is_valid_slug",
    "looks_secret",
]

# --------------------------------------------------------------------------- identifiers
DEVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
CONTROL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*(\.[a-z0-9][a-z0-9_-]*)*$")  # dotted: "main.mics.mute"
OPTION_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")  # URL segment: /panel/<slug>
DRIVER_KIND_RE = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)*$")  # "x32.osc", "qlcplus.ws", "sim"
ICON_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")  # sprite symbol id
RESERVED_SECRET_NAMES: Final = frozenset({"session_key", "pin_pepper", "setup_token"})
"""Internal secrets under ``secrets/`` that a device reference may never resolve: a device row is
editable data, and its resolved secret is sent to whatever host the device config names."""
ENV_SECRET_PREFIX: Final = "AUTOMATION_SECRET_"  # noqa: S105 - a variable-name prefix, not a secret
"""``env:`` device secret references must name a variable with this prefix (never ``HOME``, ``PATH``
or another service credential in the server's environment)."""
SECRET_REF_RE = re.compile(
    r"^(file:(?!(?:session_key|pin_pepper|setup_token)$)[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}"
    r"|env:AUTOMATION_SECRET_[A-Za-z0-9_]{1,80})$"
)
CONTROL_ID_MAX = 64

# Inline-secret detection for device config keys (snake_case, kebab-case, dotted and camelCase are
# split into words first, so "web_password", "qlcPassword" and "api-key" all match, "bypass" does not).
_SECRET_WORDS: Final = frozenset(
    {"password", "passwd", "pass", "pwd", "passphrase", "secret", "token", "apikey", "credential",
     "credentials", "privatekey", "pin"}
)  # fmt: skip
_SECRET_PAIRS: Final = frozenset({("api", "key"), ("private", "key"), ("access", "key"), ("secret", "key")})
_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")


def looks_secret(key: str) -> bool:
    """True when a config key looks like it holds a secret value (``password``, ``web_password``,
    ``qlcPassword``, ``api_key``, ``token``, a bare ``key``...). Secrets belong in ``secrets/`` and
    are referenced with ``Device.secret``; they never go into the DB or a seed file."""
    words = [w.lower() for w in _WORD_RE.findall(key)]
    if words == ["key"]:
        return True
    if any(w in _SECRET_WORDS for w in words):
        return True
    return any(pair in _SECRET_PAIRS for pair in itertools.pairwise(words))


def find_inline_secrets(value: Any, path: str = "") -> list[str]:
    """Dotted paths of every secret-looking key in ``value``, searched through nested tables/lists."""
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            here = f"{path}.{key}" if path else str(key)
            if looks_secret(str(key)):
                found.append(here)
            found.extend(find_inline_secrets(item, here))
    elif isinstance(value, list | tuple):
        for index, item in enumerate(value):
            found.extend(find_inline_secrets(item, f"{path}[{index}]"))
    return found


def _matches(pattern: re.Pattern[str], what: str, max_len: int | None = None) -> AfterValidator:
    def check(value: str) -> str:
        if (max_len is not None and len(value) > max_len) or not pattern.fullmatch(value):
            raise ValueError(f"invalid {what} {value!r}")
        return value

    return AfterValidator(check)


DeviceId = Annotated[str, _matches(DEVICE_ID_RE, "device id")]
ControlId = Annotated[str, _matches(CONTROL_ID_RE, "control id", CONTROL_ID_MAX)]
OptionKey = Annotated[str, _matches(OPTION_KEY_RE, "option key")]
PanelSlug = Annotated[str, _matches(SLUG_RE, "panel slug")]
DriverKind = Annotated[str, _matches(DRIVER_KIND_RE, "driver kind", 64)]
IconName = Annotated[str, _matches(ICON_RE, "icon name")]
SecretRef = Annotated[
    str,
    _matches(
        SECRET_REF_RE,
        "secret reference (use 'file:<name>' for a file under secrets/ other than session_key, "
        f"pin_pepper and setup_token, or 'env:{ENV_SECRET_PREFIX}<NAME>')",
    ),
]
Label = Annotated[str, Field(min_length=1, max_length=80)]


def is_valid_slug(value: str) -> bool:
    """True when ``value`` is a well-formed panel slug (use in route handlers before lookups)."""
    return bool(SLUG_RE.fullmatch(value))


# --------------------------------------------------------------------------- enums
class ControlKind(enum.StrEnum):
    SCENE_GROUP = "scene_group"  # tile grid, one option active
    LEVEL = "level"  # fader, value 0..1
    MUTE = "mute"  # button, True = muted


class BindingRole(enum.StrEnum):
    BOTH = "both"  # commands go here and state is read from here
    COMMAND = "command"  # send only (e.g. QLC+ OSC pulses)
    FEEDBACK = "feedback"  # listen only (e.g. QLC+ WS function status)


class ConfirmMode(enum.StrEnum):
    NONE = "none"
    HOLD = "hold"  # hold-to-confirm on the wall panel


class Section(enum.StrEnum):
    MAIN = "main"
    ADVANCED = "advanced"


class Theme(enum.StrEnum):
    DARK = "dark"
    LIGHT = "light"
    SYSTEM = "system"


class PanelAuthMode(enum.StrEnum):
    PAIRING = "pairing"
    ALLOWLIST = "allowlist"
    OPEN = "open"


class DisplayLaw(enum.StrEnum):
    PERCENT = "percent"
    X32_DB = "x32_db"


class CommandOp(enum.StrEnum):
    """Operations on a control (architecture §6.2)."""

    SELECT = "select"  # scene_group: activate option <key>; no-op if already active/pending
    FORCE_SELECT = "force_select"  # scene_group: re-send even if active (advanced/admin only)
    SET = "set"  # level: float 0..1; mute: bool
    TOGGLE = "toggle"  # mute: API callers only (panels always send absolute `set`)


CommandCode = Literal[
    "forbidden", "unknown_control", "invalid", "broken", "unavailable", "device_error", "rate"
]
"""Machine-readable command failure codes, shared by ``CommandResult``, the live ``ack`` and the API's
``ActionOut`` (``rate`` = the socket's token bucket refused the command; it never reached the service)."""


class ActorType(enum.StrEnum):
    """Who caused something (audit ``actor_type``)."""

    USER = "user"
    PANEL = "panel"
    API = "api"
    SYSTEM = "system"
    DEVICE = "device"


# --------------------------------------------------------------------------- models
class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Device(_Model):
    """A device connection. Only drivers interpret ``config``; panels never see it."""

    id: DeviceId
    name: Label
    driver: DriverKind
    enabled: bool = True
    group: Label | None = None
    """Status-chip label on kiosk headers ("Lights", "Sound"; architecture §11.2). Devices with the
    same group share one chip whose status is the worst health among them; ``None`` = no chip."""
    config: dict[str, Any] = Field(default_factory=dict)
    """Driver-specific settings, validated by the driver's ``config_model`` (not here)."""
    secret: SecretRef | None = None
    """Reference to a secret (``file:<name>`` under ``secrets/`` or ``env:AUTOMATION_SECRET_<NAME>``);
    never the value."""

    @field_validator("config")
    @classmethod
    def _no_inline_secrets(cls, config: dict[str, Any]) -> dict[str, Any]:
        if found := find_inline_secrets(config):
            raise ValueError(
                f"{', '.join(repr(k) for k in found)} looks like a secret; store it under secrets/ and "
                f'set secret = "file:<name>" (or "env:{ENV_SECRET_PREFIX}<NAME>") instead'
            )
        return config


DEFAULT_SETTLE_S: Final = 3.0
"""Default ``ControlParams.settle_s``."""
MAX_SETTLE_S: Final = 60.0


class ControlParams(_Model):
    """Per-control tuning (architecture §6.2)."""

    display: DisplayLaw = DisplayLaw.PERCENT
    step: float = Field(0.01, gt=0.0, le=1.0)
    hard_max: float = Field(1.0, ge=0.0, le=1.0)
    """Absolute cap for everyone, admin included."""
    reassert_on: tuple[DeviceId, ...] = ()
    """Re-send the last commanded value when one of these devices comes back ONLINE. Not a foreign
    key: an unknown device here is a soft error (:meth:`SiteConfig.shape_issues`), never a load failure;
    ``Repo`` refuses to create one."""
    settle_s: float = Field(DEFAULT_SETTLE_S, ge=0.0, le=MAX_SETTLE_S)
    """``scene_group`` only: about the longest fade-out between looks, in seconds. Looks that report
    running side by side within this window after a look change are a crossfade, not an error: a
    select stays PENDING and a desk change shows the newest look without an error until it passes;
    only then "Previous look still running" / "Several looks running" (architecture §7.3). 0 = report a
    mix at once (the confirm window still applies to a select)."""


class Binding(_Model):
    """Where a control (or option) meets a device address (architecture §6.3)."""

    device: DeviceId
    address: str = Field(min_length=1, max_length=256)
    role: BindingRole = BindingRole.BOTH
    min: float = Field(0.0, ge=0.0, le=1.0)
    max: float = Field(1.0, ge=0.0, le=1.0)
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _distinct_range(self) -> Self:
        if self.min == self.max:
            raise ValueError("binding min and max must differ")
        return self

    @property
    def sends(self) -> bool:
        """True when commands go to this binding."""
        return self.role in (BindingRole.BOTH, BindingRole.COMMAND)

    @property
    def reads(self) -> bool:
        """True when state is read from this binding."""
        return self.role in (BindingRole.BOTH, BindingRole.FEEDBACK)


class Option(_Model):
    """One choice of a ``scene_group`` control."""

    key: OptionKey
    label: Label
    icon: IconName | None = None
    confirm: ConfirmMode = ConfirmMode.NONE
    bindings: tuple[Binding, ...] = ()


class Control(_Model):
    """What panels refer to. A control never names an IP, path or device kind directly."""

    id: ControlId
    kind: ControlKind
    label: Label
    icon: IconName | None = None
    params: ControlParams = Field(default_factory=ControlParams)
    options: tuple[Option, ...] = ()
    """``scene_group`` only."""
    bindings: tuple[Binding, ...] = ()
    """``level`` / ``mute`` only."""

    @field_validator("options")
    @classmethod
    def _unique_options(cls, options: tuple[Option, ...]) -> tuple[Option, ...]:
        _require_unique((o.key for o in options), "option key")
        return options

    def option(self, key: str) -> Option | None:
        return next((o for o in self.options if o.key == key), None)

    def iter_bindings(self) -> Iterator[tuple[str | None, Binding]]:
        """Yield ``(option_key, binding)``; ``option_key`` is None for control-level bindings."""
        for binding in self.bindings:
            yield None, binding
        for option in self.options:
            for binding in option.bindings:
                yield option.key, binding

    def device_ids(self) -> set[str]:
        return {b.device for _, b in self.iter_bindings()}

    def scene_key(self, value: object) -> str | None:
        """``value`` as an option key of this scene group (a string; not checked against
        :attr:`options`), or None: another kind of control, or no look (``None`` / not a string)."""
        return value if self.kind is ControlKind.SCENE_GROUP and isinstance(value, str) else None


@dataclass(frozen=True, slots=True)
class LookFilter:
    """The looks of a scene group one placement shows and lets panel actors select: its **look
    filter** (stored as the placement's ``options``; :meth:`Placement.option_filter` builds this).
    Every look (:attr:`shows_all`), only :attr:`keys`, or — failing closed — none
    (:attr:`fails_closed`). A runtime value only: never stored, never sent."""

    keys: frozenset[str] | None = None
    """The option keys shown; None = every look, an empty set = none (fail closed)."""

    @classmethod
    def only(cls, keys: Iterable[str]) -> LookFilter:
        """A filter showing exactly ``keys`` (none at all: fail closed)."""
        return cls(frozenset(keys))

    @property
    def shows_all(self) -> bool:
        return self.keys is None

    @property
    def fails_closed(self) -> bool:
        """True when it shows and grants no look ("Needs setup"): a filter none of whose keys exists."""
        return self.keys is not None and not self.keys

    def allows(self, key: str) -> bool:
        """True when look ``key`` is shown (and may be selected) through this filter."""
        return self.keys is None or key in self.keys


EVERY_LOOK: Final = LookFilter()
"""The filter of a placement without one (and of actors that reach every look)."""
NO_LOOK: Final = LookFilter(frozenset())
"""The fail-closed filter: no look shown or granted."""


class Placement(_Model):
    """A control placed on a panel section (architecture §6.1)."""

    control: ControlId
    section: Section = Section.MAIN
    position: int = Field(0, ge=0)
    max_level: float | None = Field(None, ge=0.0, le=1.0)
    """Level cap for panel actors on this section (``None`` = no cap beyond ``hard_max``)."""
    mute: ControlId | None = None
    """Paired mute control shown under the fader."""
    label_override: Label | None = None
    options: tuple[OptionKey, ...] | None = None
    """``scene_group`` only: the option keys ("looks") this placement shows and lets panel actors
    select (``None`` = all of them). Duplicates are dropped silently. Keys the control does not have
    are ignored (a filter where some keys are stale keeps working with the others). **Fail closed:**
    when none of the listed keys exists — or the list is empty, which is how ``Repo`` reads a stored
    filter it cannot parse — the placement shows **no** look and grants none (its section says "Needs
    setup" for that control); a stale or broken filter must never reveal looks it was meant to hide.
    Both are reported as the ``placement_options`` warning by :meth:`SiteConfig.shape_issues`. The
    control's own ``options`` are never filtered, so selecting a shown look still stops a hidden one."""

    @field_validator("options")
    @classmethod
    def _dedupe_options(cls, options: tuple[str, ...] | None) -> tuple[str, ...] | None:
        return None if options is None else tuple(dict.fromkeys(options))

    def shown_options(self, control: Control) -> tuple[Option, ...]:
        """The options of ``control`` this placement shows, in the control's order (see ``options``;
        empty for a fail-closed filter)."""
        if self.options is None or control.kind is not ControlKind.SCENE_GROUP:
            return control.options
        wanted = set(self.options)
        return tuple(o for o in control.options if o.key in wanted)

    def option_filter(self, control: Control) -> LookFilter:
        """The look filter of this placement as a :class:`LookFilter`: the option keys a panel actor
        sees and may select here (every look when none is set or every look is listed; none when it
        fails closed)."""
        if self.options is None or control.kind is not ControlKind.SCENE_GROUP:
            return EVERY_LOOK
        shown = self.shown_options(control)
        return (
            EVERY_LOOK
            if shown and len(shown) == len(control.options)
            else LookFilter.only(o.key for o in shown)
        )

    def needs_looks(self, control: Control) -> bool:
        """A scene group placement whose look filter shows no existing look (fail closed: "Needs
        setup"; :attr:`LookFilter.fails_closed`)."""
        return self.option_filter(control).fails_closed


class Panel(_Model):
    """One wall location (``/panel/<slug>``). Several kiosks may share a slug."""

    slug: PanelSlug
    name: Label
    theme: Theme = Theme.DARK
    auth_mode: PanelAuthMode | None = None
    """``None`` = the site default (setting ``panel.auth_mode``)."""
    allowed_cidrs: tuple[str, ...] = ()
    settings: dict[str, Any] = Field(default_factory=dict)
    placements: tuple[Placement, ...] = ()

    @field_validator("allowed_cidrs")
    @classmethod
    def _cidrs(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(str(ipaddress.ip_network(item.strip(), strict=False)) for item in value)

    @field_validator("placements")
    @classmethod
    def _unique_placements(cls, placements: tuple[Placement, ...]) -> tuple[Placement, ...]:
        _require_unique((f"{p.section.value}:{p.control}" for p in placements), "placement (section:control)")
        return placements

    def section(self, section: Section) -> list[Placement]:
        """Placements of one section, ordered by position (stable for equal positions)."""
        return sorted((p for p in self.placements if p.section == section), key=lambda p: p.position)

    def placement(self, control_id: str, section: Section) -> Placement | None:
        return next((p for p in self.placements if p.control == control_id and p.section == section), None)

    def control_ids(self, section: Section | None = None) -> set[str]:
        """Controls placed on this panel (including paired mutes), optionally for one section."""
        ids: set[str] = set()
        for p in self.placements:
            if section is None or p.section == section:
                ids.add(p.control)
                if p.mute:
                    ids.add(p.mute)
        return ids


class SiteConfig(_Model):
    """Everything a site runs from: the aggregate of devices, controls and panels."""

    devices: tuple[Device, ...] = ()
    controls: tuple[Control, ...] = ()
    panels: tuple[Panel, ...] = ()

    @model_validator(mode="after")
    def _structure(self) -> Self:
        _require_unique((d.id for d in self.devices), "device id")
        _require_unique((c.id for c in self.controls), "control id")
        _require_unique((p.slug for p in self.panels), "panel slug")
        device_ids = {d.id for d in self.devices}
        control_ids = {c.id for c in self.controls}
        errors: list[str] = []
        for control in self.controls:
            for option_key, binding in control.iter_bindings():
                if binding.device not in device_ids:
                    where = f"{control.id}" + (f" option {option_key!r}" if option_key else "")
                    errors.append(f"{where}: binding refers to unknown device {binding.device!r}")
        for panel in self.panels:
            for p in panel.placements:
                if p.control not in control_ids:
                    errors.append(f"panel {panel.slug!r}: placement refers to unknown control {p.control!r}")
                if p.mute is not None and p.mute not in control_ids:
                    errors.append(f"panel {panel.slug!r}: mute pairing refers to unknown control {p.mute!r}")
        if errors:
            raise ValueError("; ".join(errors))
        return self

    # ------------------------------------------------------------------ lookups
    def device(self, device_id: str) -> Device | None:
        return next((d for d in self.devices if d.id == device_id), None)

    def control(self, control_id: str) -> Control | None:
        return next((c for c in self.controls if c.id == control_id), None)

    def panel(self, slug: str) -> Panel | None:
        return next((p for p in self.panels if p.slug == slug), None)

    def devices_by_id(self) -> dict[str, Device]:
        return {d.id: d for d in self.devices}

    def controls_by_id(self) -> dict[str, Control]:
        return {c.id: c for c in self.controls}

    def is_empty(self) -> bool:
        return not (self.devices or self.controls or self.panels)

    # ------------------------------------------------------------------ soft checks
    def shape_issues(self) -> list[Issue]:
        """Data-only problems that make a control (or placement) unusable but must not stop a load.

        Every entry is a :class:`~automation_server.core.issues.Issue`. Seed import refuses the file
        when any of them is an error; at runtime ``core.validate`` folds them into the report, and a
        control with an error is rendered broken ("Needs setup").
        """
        issues: list[Issue] = []
        controls = self.controls_by_id()
        device_ids = {d.id for d in self.devices}

        def control_error(code: str, control: Control, message: str, option: str | None = None) -> None:
            issues.append(Issue(Severity.ERROR, code, message, control_id=control.id, option_key=option))

        for c in self.controls:
            if c.kind is ControlKind.SCENE_GROUP:
                if not c.options:
                    control_error("no_options", c, f"{c.id}: a scene_group needs at least one option")
                if c.bindings:
                    control_error(
                        "bindings_on_scene_group",
                        c,
                        f"{c.id}: a scene_group binds per option, not on the control",
                    )
                for o in c.options:
                    if not any(b.sends for b in o.bindings):
                        control_error(
                            "no_command_binding",
                            c,
                            f"{c.id} option {o.key!r}: needs at least one command binding",
                            o.key,
                        )
            else:
                if c.options:
                    control_error(
                        "options_on_non_scene_group", c, f"{c.id}: only scene_group controls have options"
                    )
                if not any(b.sends for b in c.bindings):
                    control_error("no_command_binding", c, f"{c.id}: needs at least one command binding")
            for dev in c.params.reassert_on:
                if dev not in device_ids:
                    issues.append(
                        Issue(
                            Severity.ERROR,
                            "unknown_device",
                            f"{c.id}: reassert_on refers to unknown device {dev!r}",
                            control_id=c.id,
                            device_id=dev,
                        )
                    )
        for panel in self.panels:
            for p in panel.placements:
                paired = controls.get(p.mute) if p.mute is not None else None
                if paired is not None and paired.kind is not ControlKind.MUTE:
                    issues.append(
                        Issue(
                            Severity.ERROR,
                            "mute_pairing_kind",
                            f"panel {panel.slug!r}: {p.mute!r} paired as mute is a {paired.kind}",
                            panel_slug=panel.slug,
                        )
                    )
                placed = controls.get(p.control)
                if p.max_level is not None and placed is not None and placed.kind is not ControlKind.LEVEL:
                    issues.append(
                        Issue(
                            Severity.ERROR,
                            "max_level_kind",
                            f"panel {panel.slug!r}: max_level set on non-level control {p.control!r}",
                            panel_slug=panel.slug,
                        )
                    )
                if p.options is not None and placed is not None:
                    issues.extend(_placement_option_issues(panel.slug, p, placed))
        return issues


def _placement_option_issues(slug: str, placement: Placement, control: Control) -> list[Issue]:
    """``placement_options`` warnings for one placement's look filter (never an error: a stale filter
    must not mark the control broken on every panel or block a seed import)."""
    where = f"panel {slug!r}: {placement.section.value} placement of {control.id!r}"

    def warn(message: str) -> Issue:
        return Issue(Severity.WARNING, "placement_options", f"{where} {message}", panel_slug=slug)

    if control.kind is not ControlKind.SCENE_GROUP:
        return [warn("lists options, but only a scene_group has options (ignored)")]
    known = {o.key for o in control.options}
    unknown = [key for key in placement.options or () if key not in known]
    issues: list[Issue] = []
    if unknown:
        issues.append(warn(f"lists unknown options {', '.join(map(repr, unknown))} (ignored)"))
    if len(unknown) == len(placement.options or ()):
        issues.append(warn("shows no existing option, so it shows none (Needs setup): pick its looks again"))
    return issues


def _require_unique(values: Iterable[str], what: str) -> None:
    seen: set[str] = set()
    dupes: list[str] = []
    for value in values:
        if value in seen:
            dupes.append(value)
        seen.add(value)
    if dupes:
        raise ValueError(f"duplicate {what}: {', '.join(sorted(set(dupes)))}")
