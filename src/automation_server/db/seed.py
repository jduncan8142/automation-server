"""Seed TOML ⇄ :class:`SiteConfig` ⇄ database (architecture §6.6, §8.5).

Seed format (TOML 1.0, as parsed by ``tomllib``)::

    [devices.<id>]                       # name, driver, enabled?, group?, secret? + driver config keys
    name = "Mixing console"
    driver = "x32.osc"
    group = "Sound"                      # kiosk status chip (optional)
    host = "192.0.2.10"                  # every other key is driver config
    secret = "file:console_password"     # a *reference*; secret values never enter the DB

    [[controls]]                         # id, kind, label, icon?, bindings? + params
    id = "main.volume"                   # params: display, step, hard_max, reassert_on, settle_s
    kind = "level"                       #   (settle_s: scene_group only, seconds, default 3: about
    display = "x32_db"                   #   the longest fade-out between looks; 0..60)
    bindings = [{ device = "x32", address = "/main/st/mix/fader" }]

    [[controls.options]]                 # scene_group only: key, label, icon?, confirm?, bindings
    key = "full"

    [[panels]]                           # slug, name, theme?, auth_mode?, allowed_cidrs?, settings?
    slug = "main"                        # placement keys: control, max_level?, mute?, label_override?,
    main = [                             #   options? (scene_group: the option keys shown; omit = all)
      { control = "main.volume", mute = "main.mute", max_level = 0.75 },
      { control = "main.lights", options = ["full", "off"] },
    ]                                    # (a list none of whose keys exists — or an empty list, as
                                         #  export writes a filter stored broken — fails closed: no
                                         #  look shown there, "Needs setup"; a placement_options warning)
    advanced = [{ control = "main.volume", max_level = 0.875, label_override = "Main" }]

Parsing validates the structure (pydantic models) and the data-only checks
(:meth:`SiteConfig.shape_issues`); :func:`import_site` runs the full §6.4 validator
(``core.validate.validate_site``, with driver checks when given a registry) and refuses the file on any
error before writing. Inline secrets in device config are rejected by the model itself
(:func:`~automation_server.core.model.looks_secret`). Export writes the DB back with ``tomli-w`` so the
configuration can live in git.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import tomli_w
from pydantic import ValidationError

from automation_server.core.issues import Issue
from automation_server.core.model import (
    Control,
    ControlParams,
    Device,
    Panel,
    Placement,
    Section,
    SiteConfig,
)
from automation_server.core.validate import validate_site
from automation_server.db.repo import Repo

if TYPE_CHECKING:
    from automation_server.auth.secrets import SecretStore
    from automation_server.drivers.registry import DriverRegistry

__all__ = [
    "SeedError",
    "dump_seed",
    "dumps_seed",
    "export_file",
    "export_text",
    "import_file",
    "import_site",
    "load_seed_file",
    "parse_seed",
    "parse_seed_text",
]

DEVICE_KEYS: Final = frozenset({"name", "driver", "enabled", "group", "secret", "config"})
CONTROL_KEYS: Final = frozenset({"id", "kind", "label", "icon", "options", "bindings", "params"})
PARAM_KEYS: Final = frozenset(ControlParams.model_fields)
PANEL_KEYS: Final = frozenset(
    {"slug", "name", "theme", "auth_mode", "allowed_cidrs", "settings", "main", "advanced"}
)
PLACEMENT_KEYS: Final = frozenset({"control", "max_level", "mute", "label_override", "options"})

HEADER: Final = (
    "# Site seed exported by automation-server. Import with:\n"
    "#   automation-server seed import --replace <file>\n"
    '# Secret values are never exported: devices carry `secret = "file:<name>"` references.\n\n'
)


class SeedError(ValueError):
    """The seed is invalid. ``errors`` lists every problem found."""

    def __init__(self, errors: list[str] | str) -> None:
        self.errors = [errors] if isinstance(errors, str) else list(errors)
        super().__init__("invalid seed: " + "; ".join(self.errors))


# --------------------------------------------------------------------------- TOML -> model
def parse_seed(data: Mapping[str, Any]) -> SiteConfig:
    """Build a validated :class:`SiteConfig` from parsed seed TOML. Raises :class:`SeedError`."""
    errors: list[str] = []
    unknown = set(data) - {"devices", "controls", "panels"}
    if unknown:
        errors.append(f"unknown top-level keys: {', '.join(sorted(unknown))}")

    devices = [_device(dev_id, raw, errors) for dev_id, raw in _table(data, "devices", errors).items()]
    controls = [_control(raw, i, errors) for i, raw in enumerate(_array(data, "controls", errors))]
    panels = [_panel(raw, i, errors) for i, raw in enumerate(_array(data, "panels", errors))]
    if errors:
        raise SeedError(errors)
    try:
        site = SiteConfig.model_validate({"devices": devices, "controls": controls, "panels": panels})
    except ValidationError as exc:
        raise SeedError(_pydantic_errors(exc)) from None
    _refuse_errors(site.shape_issues())
    return site


def _refuse_errors(issues: list[Issue]) -> None:
    errors = [i.message for i in issues if i.is_error]
    if errors:
        raise SeedError(errors)


def parse_seed_text(text: str) -> SiteConfig:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SeedError(f"TOML syntax error: {exc}") from None
    return parse_seed(data)


def load_seed_file(path: Path | str) -> SiteConfig:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SeedError(f"cannot read {path}: {exc.strerror or exc}") from None
    return parse_seed_text(text)


def _table(data: Mapping[str, Any], key: str, errors: list[str]) -> Mapping[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, Mapping):
        errors.append(f"[{key}] must be a table of tables")
        return {}
    return value


def _array(data: Mapping[str, Any], key: str, errors: list[str]) -> list[Any]:
    value = data.get(key, [])
    if not isinstance(value, list):
        errors.append(f"{key} must be an array of tables ([[{key}]])")
        return []
    return value


def _device(dev_id: str, raw: Any, errors: list[str]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        errors.append(f"devices.{dev_id} must be a table")
        return {}
    config: dict[str, Any] = {}
    nested = raw.get("config", {})
    if not isinstance(nested, Mapping):
        errors.append(f"devices.{dev_id}.config must be a table")
    else:
        config.update(nested)
    config.update({k: v for k, v in raw.items() if k not in DEVICE_KEYS})
    return {
        "id": dev_id,
        "name": raw.get("name"),
        "driver": raw.get("driver"),
        "enabled": raw.get("enabled", True),
        "group": raw.get("group"),
        "secret": raw.get("secret"),
        "config": config,
    }


def _control(raw: Any, index: int, errors: list[str]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        errors.append(f"controls[{index}] must be a table")
        return {}
    where = f"controls[{index}] ({raw.get('id', '?')})"
    unknown = set(raw) - CONTROL_KEYS - PARAM_KEYS
    if unknown:
        errors.append(f"{where}: unknown keys {', '.join(sorted(unknown))}")
    params: dict[str, Any] = {}
    nested = raw.get("params", {})
    if isinstance(nested, Mapping):
        params.update(nested)
    else:
        errors.append(f"{where}: params must be a table")
    params.update({k: raw[k] for k in PARAM_KEYS if k in raw})
    control = {k: raw[k] for k in ("id", "kind", "label", "icon", "options", "bindings") if k in raw}
    control["params"] = params
    return control


def _panel(raw: Any, index: int, errors: list[str]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        errors.append(f"panels[{index}] must be a table")
        return {}
    where = f"panels[{index}] ({raw.get('slug', '?')})"
    unknown = set(raw) - PANEL_KEYS
    if unknown:
        errors.append(f"{where}: unknown keys {', '.join(sorted(unknown))}")
    placements: list[dict[str, Any]] = []
    for section in Section:
        items = raw.get(section.value, [])
        if not isinstance(items, list):
            errors.append(f"{where}: {section.value} must be an array of inline tables")
            continue
        for position, item in enumerate(items):
            if not isinstance(item, Mapping):
                errors.append(f"{where}: {section.value}[{position}] must be a table")
                continue
            bad = set(item) - PLACEMENT_KEYS
            if bad:
                errors.append(f"{where}: {section.value}[{position}] unknown keys {', '.join(sorted(bad))}")
            # ``options = []`` is accepted: it fails closed (no look; shape_issues warns), which is how a
            # filter stored broken exports, so such a backup still restores. Omit the key for every look.
            placements.append({**item, "section": section.value, "position": position})
    panel = {
        k: raw[k] for k in ("slug", "name", "theme", "auth_mode", "allowed_cidrs", "settings") if k in raw
    }
    panel["placements"] = placements
    return panel


def _pydantic_errors(exc: ValidationError) -> list[str]:
    out = []
    for err in exc.errors(include_url=False):
        loc = ".".join(str(part) for part in err["loc"])
        out.append(f"{loc}: {err['msg']}" if loc else err["msg"])
    return out


# --------------------------------------------------------------------------- model -> TOML
def dump_seed(site: SiteConfig) -> dict[str, Any]:
    """Seed-shaped plain data for ``tomli_w`` (defaults omitted, placements split by section)."""
    return {
        "devices": {d.id: _dump_device(d) for d in site.devices},
        "controls": [_dump_control(c) for c in site.controls],
        "panels": [_dump_panel(p) for p in site.panels],
    }


def dumps_seed(site: SiteConfig, *, header: bool = True) -> str:
    text = tomli_w.dumps(dump_seed(site))
    return (HEADER + text) if header else text


def _dump_device(device: Device) -> dict[str, Any]:
    out: dict[str, Any] = {"name": device.name, "driver": device.driver}
    if not device.enabled:
        out["enabled"] = False
    if device.group:
        out["group"] = device.group
    if device.secret:
        out["secret"] = device.secret
    flat = {k: v for k, v in device.config.items() if k not in DEVICE_KEYS}
    clashing = {k: v for k, v in device.config.items() if k in DEVICE_KEYS}
    out.update(flat)
    if clashing:
        out["config"] = clashing
    return out


def _dump_control(control: Control) -> dict[str, Any]:
    data = control.model_dump(mode="json", exclude_defaults=True, exclude={"params"})
    params = control.params.model_dump(mode="json", exclude_defaults=True)
    out: dict[str, Any] = {"id": data.pop("id"), "kind": data.pop("kind"), "label": data.pop("label")}
    out.update({k: v for k, v in data.items() if k not in ("options", "bindings")})
    out.update(params)
    if "bindings" in data:
        out["bindings"] = data["bindings"]
    if "options" in data:
        out["options"] = data["options"]  # [[controls.options]] tables come last
    return out


def _dump_panel(panel: Panel) -> dict[str, Any]:
    data = panel.model_dump(mode="json", exclude_defaults=True, exclude={"placements"})
    out: dict[str, Any] = {"slug": panel.slug, "name": panel.name, "theme": panel.theme.value}
    out.update({k: v for k, v in data.items() if k not in out})
    for section in Section:
        items = [_dump_placement(p) for p in panel.section(section)]
        if items:
            out[section.value] = items
    return out


def _dump_placement(placement: Placement) -> dict[str, Any]:
    fields = placement.model_dump(mode="json", exclude_defaults=True, exclude={"section", "position"})
    return {"control": placement.control} | fields  # "control" first for readability


# --------------------------------------------------------------------------- DB
def import_site(
    repo: Repo,
    site: SiteConfig,
    *,
    replace: bool = False,
    registry: DriverRegistry | None = None,
    secrets: SecretStore | None = None,
) -> None:
    """Validate ``site`` with the §6.4 validator, then write it to the DB.

    Raises :class:`SeedError` on any validation error (warnings pass). With ``registry`` (and
    ``secrets``) the driver-level checks run too. Without ``replace`` the site tables must be empty.
    """
    _refuse_errors(validate_site(site, registry=registry, secrets=secrets).issues)
    if not replace and not repo.is_empty():
        raise SeedError("the database already has a site configuration; use --replace to overwrite it")
    repo.replace_site(site)


def import_file(
    repo: Repo,
    path: Path | str,
    *,
    replace: bool = False,
    registry: DriverRegistry | None = None,
    secrets: SecretStore | None = None,
) -> SiteConfig:
    """Validate a seed file completely, then import it. Returns the imported site."""
    site = load_seed_file(path)
    import_site(repo, site, replace=replace, registry=registry, secrets=secrets)
    return site


def export_text(repo: Repo) -> str:
    return dumps_seed(repo.load_site())


def export_file(repo: Repo, path: Path | str) -> Path:
    """Write the seed atomically (unpredictable temp file in the target directory, then rename)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = export_text(repo)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise
    return path
