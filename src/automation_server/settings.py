"""Instance settings: environment variables + ``<data_dir>/config.toml`` (architecture §8.1-8.3).

Precedence (highest first): explicit keyword arguments, ``AUTOMATION_*`` environment variables
(nested with ``__``, e.g. ``AUTOMATION_SERVER__PORT=9100``), ``config.toml`` in the data dir, defaults.

The data directory itself resolves as: explicit ``data_dir=`` > ``AUTOMATION_DATA_DIR`` >
``$STATE_DIRECTORY`` (systemd ``StateDirectory=``) > ``./instance``. It cannot be set from
``config.toml``, because that file lives inside it.

A malformed ``config.toml`` raises a pydantic ``ValidationError``: bad *config* stops startup.
"""

from __future__ import annotations

import ipaddress
import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    InitSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

__all__ = [
    "BRAND_ASSET_SUFFIXES",
    "BrandSettings",
    "SecuritySettings",
    "SeedSettings",
    "ServerSettings",
    "Settings",
    "resolve_data_dir",
]

ENV_PREFIX = "AUTOMATION_"
CONFIG_FILENAME = "config.toml"
DEFAULT_DATA_DIR = Path("instance")

BRAND_ASSET_SUFFIXES = frozenset({".svg", ".png", ".ico", ".webp", ".jpg", ".jpeg", ".woff2", ".woff"})
"""The only file types ``/brand/<file>`` serves and ``init`` copies from an instance pack."""

HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
# Font family names end up inside generated CSS, so only a conservative character set is allowed.
FONT_NAME_RE = re.compile(r"^[A-Za-z0-9 _-]{1,64}$")
# Brand asset paths are relative to the data dir and must live in its public ``brand/`` directory
# (served at the same URL path), never next to ``secrets/`` or ``app.db``.
ASSET_PATH_RE = re.compile(r"^brand/(?!.*\.\.)(?!.*//)[A-Za-z0-9_./-]{1,200}$")
ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$|^https?://\[[0-9A-Fa-f:.]+\](:[0-9]{1,5})?$")


def resolve_data_dir(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the instance data directory (see module docstring for the order)."""
    if explicit is not None and str(explicit) != "":
        return Path(explicit).expanduser().resolve()
    env = os.environ.get(f"{ENV_PREFIX}DATA_DIR")
    if env:
        return Path(env).expanduser().resolve()
    state = os.environ.get("STATE_DIRECTORY")
    if state:
        # systemd exports a colon-separated list when several StateDirectory= entries exist.
        return Path(state.split(":", 1)[0]).expanduser().resolve()
    return DEFAULT_DATA_DIR.resolve()


def _hex_color(value: str) -> str:
    if not HEX_COLOR_RE.fullmatch(value):
        raise ValueError("must be a #rrggbb hex colour")
    return value.lower()


def _asset_path(value: str) -> str:
    if not ASSET_PATH_RE.fullmatch(value) or value.endswith("/"):
        raise ValueError(
            "must be a file under brand/ in the data dir, e.g. 'brand/logo.svg' (letters, digits, _ . / -)"
        )
    return value


HexColor = Annotated[str, AfterValidator(_hex_color)]
AssetPath = Annotated[str, AfterValidator(_asset_path)]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServerSettings(_Section):
    """HTTP server and request-hardening settings (``[server]``)."""

    host: str = "127.0.0.1"
    port: int = Field(8000, ge=1, le=65535)
    https: bool = False
    """True when served over HTTPS (directly or via a proxy): enables ``Secure`` + ``__Host-`` cookies."""
    allowed_hosts: list[str] = Field(default_factory=lambda: ["localhost", "127.0.0.1"])
    """``Host`` header allowlist for TrustedHostMiddleware (DNS-rebinding defence)."""
    trusted_origins: list[str] = Field(default_factory=list)
    """Extra origins accepted by the CSRF/CSWSH origin check, e.g. ``http://control.local:8000``."""
    proxy_headers: bool = False
    forwarded_allow_ips: str | None = None
    """Only set behind a reverse proxy, to the proxy's address (architecture §9.6)."""
    log_level: Literal["critical", "error", "warning", "info", "debug", "trace"] = "info"
    ws_max_size: int = Field(65536, ge=1024, le=1_048_576)
    limit_concurrency: int = Field(256, ge=16, le=10_000)
    """uvicorn's cap on open connections and tasks (kiosk and admin sockets included); past it new
    requests get ``503`` instead of exhausting a small board's memory."""
    build_id: str | None = None
    """Overrides the build id reported by ``/healthz`` and live snapshots. Default:
    ``<version>+<digest of the installed files>``, so every install of changed code gets a new id and
    open pages reload themselves after the restart. Set it only to pin an id (tests, a packaged build)."""
    panel_reload_hour: int | None = Field(3, ge=0, le=23)
    """Local hour (0-23) at which open kiosk pages are told to reload once a day (memory creep, the
    sliding pairing cookie); pages in use on the advanced page are retried later. None turns it off."""

    @field_validator("allowed_hosts")
    @classmethod
    def _no_wildcard_host(cls, value: list[str]) -> list[str]:
        if any(host.strip() == "*" for host in value):
            raise ValueError("'*' disables the DNS-rebinding defence; list every host name and IP instead")
        return value

    @field_validator("trusted_origins")
    @classmethod
    def _origins(cls, value: list[str]) -> list[str]:
        origins = [origin.strip().rstrip("/") for origin in value]
        for origin in origins:
            if not ORIGIN_RE.fullmatch(origin):
                raise ValueError(f"{origin!r} is not an origin like 'http://control.local:8000'")
        return origins

    @field_validator("forwarded_allow_ips")
    @classmethod
    def _proxy_ips(cls, value: str | None) -> str | None:
        if value is not None and "*" in [part.strip() for part in value.split(",")]:
            raise ValueError("'*' lets any client spoof X-Forwarded-For; set the proxy's address only")
        return value

    @model_validator(mode="after")
    def _proxy_needs_allowlist(self) -> Self:
        if self.proxy_headers and not self.forwarded_allow_ips:
            raise ValueError("proxy_headers = true needs forwarded_allow_ips set to the proxy's address")
        return self


class BrandSettings(_Section):
    """White-label brand (``[brand]``). Values are validated because they reach CSS and HTML."""

    org_name: str = Field("", max_length=100)
    product_name: str = Field("Control Panel", min_length=1, max_length=60)
    short_name: str = Field("Control", min_length=1, max_length=24)
    logo: AssetPath | None = None
    logo_dark: AssetPath | None = None
    favicon: AssetPath | None = None
    accent: HexColor = "#3b6ea5"
    accent_dark: HexColor | None = None
    font_family: str | None = None
    font_files: list[AssetPath] = Field(default_factory=list)
    support_text: str = Field("", max_length=200)

    @field_validator("font_family")
    @classmethod
    def _font_name(cls, value: str | None) -> str | None:
        if value is not None and not FONT_NAME_RE.fullmatch(value):
            raise ValueError("font_family may contain only letters, digits, spaces, '_' and '-'")
        return value


class SecuritySettings(_Section):
    """Authentication and session policy (``[security]``)."""

    session_idle_minutes: int = Field(30, ge=1, le=24 * 60)
    session_absolute_hours: int = Field(12, ge=1, le=24 * 30)
    argon2_profile: Literal["auto", "owasp", "recommended"] = "auto"
    """``auto``: OWASP-minimum Argon2id on ARM or < 4 GB RAM, otherwise pwdlib's recommended profile."""
    setup_page: bool = True
    """Allow the token-protected ``/setup`` page while there are zero users (architecture §9.3)."""
    admin_cidrs: list[str] = Field(default_factory=list)
    """When non-empty, ``/login``, ``/setup``, ``/admin/*``, ``/api/*`` and ``/ws/admin`` only answer
    clients from these networks (403 otherwise). Empty means unrestricted."""
    password_min_length: int = Field(15, ge=15, le=128)
    """NIST 800-63B-4: at least 15 characters for single-factor passwords; can only be raised."""
    hard_disable_after: int = Field(100, ge=100, le=100)
    """Consecutive failed logins that disable an account: 100, NIST 800-63B's cap (architecture §9.1).
    Not lower: failures from devices that never signed in share one ``u:<name>`` throttle key, so a
    lower cap would let anyone on the network disable an account within minutes."""
    pair_cidrs: list[str] = Field(default_factory=list)
    """When non-empty, ``POST /pair`` only accepts codes from these networks (the kiosks' VLAN or DHCP
    reservations; 403 otherwise), so a client elsewhere cannot burn outstanding pairing codes with wrong
    guesses. Empty means any address may pair."""

    @field_validator("admin_cidrs", "pair_cidrs")
    @classmethod
    def _networks(cls, value: list[str]) -> list[str]:
        return [str(ipaddress.ip_network(item.strip(), strict=False)) for item in value]


class SeedSettings(_Section):
    """First-run seed import (``[seed]``)."""

    path: Path = Path("seed.toml")
    """Seed file, relative to the data dir unless absolute."""
    import_on_first_run: bool = True


class _DataDirlessToml(TomlConfigSettingsSource):
    """``config.toml`` source that ignores a ``data_dir`` key (the file lives inside the data dir)."""

    def __call__(self) -> dict[str, Any]:
        data = super().__call__()
        data.pop("data_dir", None)
        return data


class Settings(BaseSettings):
    """All instance settings. Construct once at startup; treat as read-only afterwards."""

    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX,
        env_nested_delimiter="__",
        extra="forbid",
        validate_default=True,
    )

    data_dir: Path = Field(default_factory=resolve_data_dir)
    server: ServerSettings = Field(default_factory=ServerSettings)
    brand: BrandSettings = Field(default_factory=BrandSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    seed: SeedSettings = Field(default_factory=SeedSettings)

    @field_validator("data_dir")
    @classmethod
    def _absolute(cls, value: Path) -> Path:
        return value.expanduser().resolve()

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        explicit = None
        if isinstance(init_settings, InitSettingsSource):
            explicit = init_settings.init_kwargs.get("data_dir")
        toml = _DataDirlessToml(settings_cls, toml_file=resolve_data_dir(explicit) / CONFIG_FILENAME)
        return (init_settings, env_settings, toml)

    # ------------------------------------------------------------------ derived paths
    @property
    def config_path(self) -> Path:
        return self.data_dir / CONFIG_FILENAME

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def secrets_dir(self) -> Path:
        return self.data_dir / "secrets"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def brand_dir(self) -> Path:
        return self.data_dir / "brand"

    @property
    def seed_path(self) -> Path:
        path = self.seed.path
        return path if path.is_absolute() else self.data_dir / path
