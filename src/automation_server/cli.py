"""``automation-server``: the command-line interface (architecture §9.3, §10.4, §14).

Commands::

    serve                      run the server (one uvicorn worker, always)
    init [--from DIR]          create a data dir from an instance pack (config.toml, seed.toml, brand/)
    check [--seed FILE]        validate config and site data offline; non-zero exit on errors
    seed import [--replace] FILE | seed export [FILE]
    user create NAME [--role admin|operator] | user list
    user passwd NAME | user unlock NAME | user disable NAME
    pin set [--panel SLUG]
    panel pair-code SLUG
    simulate x32 [--host H] [--port P]
    simulate qlcplus-ws [--host H] [--port P] [--seed FILE] [--password-file FILE]
    simulate qlcplus-osc [--host H] [--port P] [--seed FILE]
    simulate shelly [--host H] [--port P] [--switches N] [--password-file FILE]
    simulate qlcplus [--host H] [--seed FILE] [--osc-port P] [--ws-port P] [--password-file FILE]
                     [--gm-path PATH]   one linked QLC+ (OSC input + web API) built from a site seed

``--data-dir`` (or ``AUTOMATION_DATA_DIR``) selects the instance; see :mod:`automation_server.settings`.
Exit codes: 0 success, 1 failure, 2 bad usage or invalid configuration (including a ``config.toml``
syntax error or a malformed environment variable).

Every command runs with ``umask 077``, so the DB, its WAL files, backups, exports and secrets are
created owner-only.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import importlib
import ipaddress
import logging
import os
import shutil
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from automation_server import __version__

__all__ = ["main"]

log = logging.getLogger("automation_server.cli")

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2

DEFAULT_CONFIG = """\
# automation-server instance configuration. Environment variables override these values
# (AUTOMATION_<SECTION>__<KEY>, e.g. AUTOMATION_SERVER__PORT=9100). Restart after editing.

[server]
host = "127.0.0.1"
port = 8000
allowed_hosts = ["localhost", "127.0.0.1"]

[brand]
product_name = "Control Panel"

[security]
admin_cidrs = []
"""


class CliError(Exception):
    """A user-facing failure; the message is printed and the exit code returned."""

    def __init__(self, message: str, code: int = EXIT_FAIL) -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- helpers
def _settings(args: argparse.Namespace) -> Any:
    from automation_server.settings import Settings, resolve_data_dir

    data_dir = resolve_data_dir(args.data_dir)
    try:
        return Settings(data_dir=data_dir)
    except (
        ValueError
    ) as exc:  # pydantic ValidationError, tomllib.TOMLDecodeError, pydantic-settings SettingsError
        raise CliError(
            f"invalid configuration in {data_dir / 'config.toml'} or environment:\n{exc}", EXIT_USAGE
        ) from exc


def _open(settings: Any, *, migrate: bool = True) -> tuple[Any, Any]:
    from automation_server.db.engine import Database
    from automation_server.db.repo import Repo

    db = Database(settings.db_path)
    if migrate:
        try:
            db.migrate(backup_dir=settings.backup_dir)
        except BaseException:  # e.g. SchemaTooNew: the caller never gets the db to close
            db.close()
            raise
    return db, Repo(db)


def _refuse_newer_database(settings: Any) -> None:
    """``serve``: a database written by a newer server is a one-line error before uvicorn starts. In
    the lifespan the same refusal would be a Starlette traceback in the journal on every restart."""
    if not settings.db_path.exists():
        return
    from automation_server.db.engine import Database
    from automation_server.db.migrations import refuse_newer

    db = Database(settings.db_path)
    try:
        refuse_newer(db)
    finally:
        db.close()


def _file_error(given: Path | str, path: Path, exc: OSError, verb: str) -> CliError:
    """A FILE argument that cannot be read or written, named by its absolute path. The installed
    ``automation-server`` wrapper runs the CLI as the service user from ``/``, so a relative path or
    an admin's home directory is rarely what the service user can reach."""
    message = f"cannot {verb} {path}: {exc.strerror or exc}"
    if not Path(given).expanduser().is_absolute() or isinstance(exc, PermissionError):
        alternative = ", or use `seed export > FILE`" if verb == "write" else ""
        message += (
            f"\n  (relative paths start at the current directory, {Path.cwd()}; the installed "
            "`automation-server` command runs as the service user from /, so give an absolute path that "
            f"user can {verb}{alternative})"
        )
    return CliError(message)


def _read_seed(given: Path | str) -> tuple[Any, str]:
    """Load and validate a seed FILE argument: ``(site, absolute path)``."""
    from automation_server.db import seed

    path = Path(given).expanduser().absolute()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise _file_error(given, path, exc, "read") from None
    except UnicodeDecodeError:
        raise CliError(f"cannot read {path}: not UTF-8 text") from None
    return seed.parse_seed_text(text), str(path)


def _secret_input(prompt: str, *, stdin: bool, confirm: bool = True) -> str:
    if stdin:
        value = sys.stdin.readline().rstrip("\r\n")
        if not value:
            raise CliError("no value on standard input")
        return value
    if not sys.stdin.isatty():
        raise CliError("not a terminal: use the --*-stdin option to pipe the value in", EXIT_USAGE)
    value = getpass.getpass(f"{prompt}: ")
    if confirm and getpass.getpass(f"{prompt} (again): ") != value:
        raise CliError("the two entries do not match")
    return value


def _cli_actor() -> str:
    """The audit ``actor_id`` of a CLI command: ``cli:<login>`` (the sudo caller when run through sudo)."""
    who = os.environ.get("SUDO_USER") or ""
    if not who:
        try:
            who = getpass.getuser()
        except (KeyError, OSError):
            who = str(os.getuid()) if hasattr(os, "getuid") else "?"
    return f"cli:{who}"


def _audit(repo: Any, action: str, *, target: str | None, detail: dict[str, Any] | None = None) -> None:
    """Write one audit row for a CLI change, with the same action codes the web uses (architecture
    §9.8), so Admin → Audit shows what was done over SSH too. Written synchronously: the CLI has no
    audit writer task."""
    from automation_server.audit import json_safe
    from automation_server.clock import SystemClock
    from automation_server.core.model import ActorType
    from automation_server.db.repo import AuditRecord

    record = AuditRecord(
        ts=SystemClock().now(),
        actor_type=ActorType.SYSTEM,
        action=action,
        actor_id=_cli_actor(),
        target=target,
        detail=json_safe({**(detail or {}), "via": "cli"}),
    )
    repo.insert_audit([record])


def _user_or_fail(repo: Any, username: str) -> Any:
    user = repo.get_user_by_username(username)
    if user is None:
        raise CliError(f"no user named {username!r}")
    return user


def _registry() -> Any:
    from automation_server.drivers.registry import load_registry

    return load_registry()


def _load_site(repo: Any) -> Any:
    """``repo.load_site()`` with a readable error for a site that fails structural validation."""
    try:
        return repo.load_site()
    except ValueError as exc:
        raise CliError(f"the stored site configuration is invalid:\n{exc}") from exc


def _secure_data_dir(data_dir: Path) -> None:
    from automation_server.db.engine import secure_directory

    secure_directory(data_dir)


def _copy_brand(source: Path, dest: Path, *, force: bool) -> tuple[int, list[str]]:
    """Copy image and font files from an instance pack's ``brand/`` (never symlinks, never READMEs)."""
    from automation_server.settings import BRAND_ASSET_SUFFIXES

    copied, skipped = 0, []
    dest.mkdir(parents=True, exist_ok=True)
    for path in sorted(source.rglob("*")):
        rel = path.relative_to(source)
        if path.is_symlink():  # rglob does not descend into symlinked directories either
            skipped.append(str(rel))
            continue
        if path.is_dir():
            continue
        if path.suffix.lower() not in BRAND_ASSET_SUFFIXES:
            if path.name.lower() != "readme.md":
                skipped.append(str(rel))
            continue
        target = dest / rel
        if target.exists() and not force:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target, follow_symlinks=False)
        copied += 1
    return copied, skipped


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def _config_warnings(settings: Any) -> list[str]:
    """Risky but valid ``config.toml`` choices that ``check`` (and so the installer) points out."""
    server, security = settings.server, settings.security
    if not server.https and not security.admin_cidrs and not _is_loopback(server.host):
        return [
            f"the admin console (/login, /admin, /api) is served over plain HTTP on {server.host} to every "
            "network that reaches it: set [security] admin_cidrs to the admin subnets "
            "(docs/runbooks/install-server.md, First configuration)"
        ]
    return []


def _warn_if_root(args: argparse.Namespace) -> None:
    """Running as root against someone else's data dir leaves root-owned files the service can't read."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    from automation_server.settings import resolve_data_dir

    data_dir = resolve_data_dir(getattr(args, "data_dir", None))
    if data_dir.exists() and data_dir.stat().st_uid != 0:
        print(
            f"warning: running as root on {data_dir}, which belongs to uid {data_dir.stat().st_uid}; "
            "files created now will be root-owned (run as the service user instead, e.g. "
            "`sudo -u <user> automation-server ...`)",
            file=sys.stderr,
        )


# --------------------------------------------------------------------------- commands
def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    settings = _settings(args)  # fail fast on bad config, before uvicorn starts
    _refuse_newer_database(settings)  # likewise a code rollback across a migration
    # The uvicorn factory builds its own Settings: pass the CLI's choices through the environment.
    os.environ["AUTOMATION_DATA_DIR"] = str(settings.data_dir)
    host = args.host or settings.server.host
    port = args.port or settings.server.port
    os.environ["AUTOMATION_SERVER__HOST"] = host
    os.environ["AUTOMATION_SERVER__PORT"] = str(port)
    level = args.log_level or settings.server.log_level
    logging.basicConfig(
        level=level.upper() if level != "trace" else "DEBUG", format="%(levelname)s %(name)s: %(message)s"
    )
    uvicorn.run(
        "automation_server.app:create_app",
        factory=True,
        host=host,
        port=port,
        workers=1,  # device sessions live in this process; never more than one worker
        reload=args.reload,
        reload_dirs=[str(Path(__file__).parent)] if args.reload else None,
        proxy_headers=settings.server.proxy_headers,
        forwarded_allow_ips=settings.server.forwarded_allow_ips,
        ws_max_size=settings.server.ws_max_size,
        limit_concurrency=settings.server.limit_concurrency,
        log_level=level,
        server_header=False,
    )
    return EXIT_OK


def cmd_init(args: argparse.Namespace) -> int:
    from automation_server.auth.secrets import SecretStore
    from automation_server.db import seed
    from automation_server.settings import resolve_data_dir

    data_dir = resolve_data_dir(args.data_dir)
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    _secure_data_dir(data_dir)
    copied: list[str] = []
    if args.from_dir:
        source = Path(args.from_dir).expanduser().resolve()
        if not source.is_dir():
            raise CliError(f"instance pack {source} is not a directory", EXIT_USAGE)
        if source == data_dir:
            raise CliError("the data directory must not be the instance pack itself", EXIT_USAGE)
        for name in ("config.toml", "seed.toml"):
            src, dst = source / name, data_dir / name
            if src.is_file() and (args.force or not dst.exists()):
                shutil.copy2(src, dst)
                copied.append(name)
        if (source / "brand").is_dir():
            assets, skipped = _copy_brand(source / "brand", data_dir / "brand", force=args.force)
            copied.append(f"brand/ ({assets} files)")
            for name in skipped:
                print(f"  skipped brand/{name} (not an image or font file, or a symlink)", file=sys.stderr)
    if not (data_dir / "config.toml").exists():
        (data_dir / "config.toml").write_text(DEFAULT_CONFIG, encoding="utf-8")
        copied.append("config.toml (default)")
    (data_dir / "brand").mkdir(exist_ok=True)

    settings = _settings(args)
    secrets = SecretStore(settings.secrets_dir)
    secrets.ensure()  # creates, tightens and verifies (refuses another owner or open modes)
    db, repo = _open(settings)
    try:
        imported = ""
        if repo.is_empty() and settings.seed_path.exists():
            site = seed.import_file(repo, settings.seed_path, registry=_registry(), secrets=secrets)
            imported = (
                f"{len(site.devices)} devices, {len(site.controls)} controls, {len(site.panels)} panels"
            )
        users = repo.count_users()
    finally:
        db.close()

    print(f"Data directory: {data_dir}")
    if copied:
        print(f"  copied: {', '.join(copied)}")
    modes = ", ".join(f"{name} {mode}" for name, mode in secrets.modes().items())
    print(f"  secrets: ok ({modes})")
    if imported:
        print(f"  seed imported: {imported}")
    if users == 0:
        print("Next: create the first admin with\n  automation-server user create <name> --role admin")
    return EXIT_OK


def cmd_check(args: argparse.Namespace) -> int:
    from automation_server.auth.secrets import SecretStore
    from automation_server.core.validate import validate_site
    from automation_server.db import seed
    from automation_server.db.migrations import SCHEMA_VERSION, refuse_newer

    settings = _settings(args)
    print(f"config: ok ({settings.config_path if settings.config_path.exists() else 'defaults'})")
    for warning in _config_warnings(settings):
        print(f"  warning: {warning}")
    if args.seed:
        site, source = _read_seed(args.seed)
    elif settings.db_path.exists():
        db, repo = _open(settings, migrate=False)
        try:
            version = refuse_newer(db)
            if version != SCHEMA_VERSION:
                raise CliError(f"database schema is v{version}, this server expects v{SCHEMA_VERSION}")
            site, source = _load_site(repo), str(settings.db_path)
        finally:
            db.close()
    elif settings.seed_path.exists():
        site, source = seed.load_seed_file(settings.seed_path), str(settings.seed_path)
    else:
        raise CliError("nothing to check: no database and no seed file (run `automation-server init`)")
    # The same §6.4 validator as startup and seed import, with drivers built (never started).
    report = validate_site(site, registry=_registry(), secrets=SecretStore(settings.secrets_dir))
    counts = f"{len(site.devices)} devices, {len(site.controls)} controls, {len(site.panels)} panels"
    print(f"site: {source}: {counts}")
    for issue in report.issues:
        print(f"  {issue.severity}: {issue.message}")
    if not report.ok:
        print(f"check failed: {len(report.errors)} error(s)")
        return EXIT_FAIL
    print("check: ok")
    return EXIT_OK


def cmd_seed_import(args: argparse.Namespace) -> int:
    from automation_server.auth.secrets import SecretStore
    from automation_server.db import seed

    settings = _settings(args)
    site, _ = _read_seed(args.file)  # validate fully before touching the DB
    db, repo = _open(settings)
    try:
        seed.import_site(
            repo, site, replace=args.replace, registry=_registry(), secrets=SecretStore(settings.secrets_dir)
        )
        counts = {"devices": len(site.devices), "controls": len(site.controls), "panels": len(site.panels)}
        _audit(repo, "seed_imported", target="site", detail={"counts": counts, "replace": bool(args.replace)})
    finally:
        db.close()
    print(f"imported {len(site.devices)} devices, {len(site.controls)} controls, {len(site.panels)} panels")
    print("restart the service to apply it: sudo systemctl restart automation-server")
    return EXIT_OK


def cmd_seed_export(args: argparse.Namespace) -> int:
    from automation_server.db import seed

    settings = _settings(args)
    db, repo = _open(settings)
    try:
        _load_site(repo)  # a clear error instead of a traceback when the stored site is unreadable
        if args.file in (None, "-"):
            sys.stdout.write(seed.export_text(repo))
        else:
            target = Path(args.file).expanduser().absolute()
            try:
                path = seed.export_file(repo, target)
            except OSError as exc:
                raise _file_error(args.file, target, exc, "write") from None
            print(f"exported to {path}", file=sys.stderr)
    finally:
        db.close()
    return EXIT_OK


def _passwords(settings: Any) -> Any:
    from automation_server.auth.passwords import Passwords

    return Passwords(settings.security.argon2_profile, min_length=settings.security.password_min_length)


def cmd_user_create(args: argparse.Namespace) -> int:
    from automation_server.auth.passwords import PasswordPolicyError, brand_words
    from automation_server.auth.secrets import SecretStore
    from automation_server.auth.sessions import normalize_username, validate_username
    from automation_server.db.repo import ConflictError

    settings = _settings(args)
    SecretStore(settings.secrets_dir).ensure()
    username = normalize_username(args.username)
    if (problem := validate_username(username)) is not None:  # the same rule as /setup and Admin → Users
        raise CliError(f"username {username!r}: {problem}", EXIT_USAGE)
    passwords = _passwords(settings)
    password = _secret_input(f"Password for {username}", stdin=args.password_stdin)
    try:
        passwords.check_policy(password, username=username, context=brand_words(settings.brand))
    except PasswordPolicyError as exc:
        raise CliError(str(exc)) from exc
    db, repo = _open(settings)
    try:
        record = repo.create_user(
            username, role=args.role, pw_hash=passwords.hash(password), display_name=args.display_name
        )
        _audit(repo, "user_created", target=username, detail={"user_id": record.id, "role": args.role})
    except ConflictError as exc:
        raise CliError(str(exc)) from exc
    finally:
        db.close()
    if SecretStore(settings.secrets_dir).consume_setup_token():
        print("first-run /setup token removed (a user exists now)")
    print(f"created {args.role} {username!r}")
    return EXIT_OK


def cmd_user_list(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db, repo = _open(settings)
    try:
        users = repo.list_users()
    finally:
        db.close()
    if not users:
        print("no users")
        return EXIT_OK
    print(f"{'USERNAME':<24} {'ROLE':<9} {'ACTIVE':<7} {'FAILURES':<9} LAST LOGIN")
    for u in users:
        last = u.last_login_at.isoformat(timespec="minutes") if u.last_login_at else "-"
        active = "yes" if u.active else "no"
        print(f"{u.username:<24} {u.role:<9} {active:<7} {u.consecutive_failures:<9} {last}")
    return EXIT_OK


def cmd_user_passwd(args: argparse.Namespace) -> int:
    from automation_server.auth.passwords import PasswordPolicyError, brand_words

    settings = _settings(args)
    passwords = _passwords(settings)
    db, repo = _open(settings)
    try:
        user = _user_or_fail(repo, args.username)
        password = _secret_input(f"New password for {user.username}", stdin=args.password_stdin)
        try:
            passwords.check_policy(password, username=user.username, context=brand_words(settings.brand))
        except PasswordPolicyError as exc:
            raise CliError(str(exc)) from exc
        repo.set_password_hash(user.id, passwords.hash(password))
        killed = repo.delete_user_sessions(user.id)
        _audit(
            repo,
            "user_password_reset",
            target=user.username,
            detail={"user_id": user.id, "sessions_ended": killed},
        )
    finally:
        db.close()
    print(f"password changed for {user.username!r}; {killed} session(s) ended")
    return EXIT_OK


def cmd_user_unlock(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db, repo = _open(settings)
    try:
        user = _user_or_fail(repo, args.username)
        repo.unlock_user(user.id)
        _audit(
            repo,
            "user_unlocked",
            target=user.username,
            detail={"user_id": user.id, "failures": user.consecutive_failures},
        )
    finally:
        db.close()
    print(f"{user.username!r} unlocked")
    return EXIT_OK


def cmd_user_disable(args: argparse.Namespace) -> int:
    settings = _settings(args)
    db, repo = _open(settings)
    try:
        user = _user_or_fail(repo, args.username)
        repo.update_user(user.id, active=False)
        killed = repo.delete_user_sessions(user.id)
        _audit(
            repo, "user_disabled", target=user.username, detail={"user_id": user.id, "sessions_ended": killed}
        )
    finally:
        db.close()
    print(f"{user.username!r} disabled; {killed} session(s) ended")
    return EXIT_OK


def cmd_pin_set(args: argparse.Namespace) -> int:
    from automation_server.audit import target_panel
    from automation_server.auth.pin import PinService
    from automation_server.auth.secrets import SecretStore

    settings = _settings(args)
    secrets = SecretStore(settings.secrets_dir)
    secrets.ensure()
    db, repo = _open(settings)
    try:
        panel_id = None
        if args.panel:
            record = repo.get_panel_record(args.panel)
            if record is None:
                raise CliError(f"no panel with slug {args.panel!r}")
            panel_id = record.id
        length = int(repo.get_setting("pin.length"))
        pin = _secret_input(f"New {length}-digit PIN", stdin=args.pin_stdin)
        rotated = (repo.get_panel_pin(panel_id) if panel_id is not None else repo.get_site_pin()) is not None
        try:  # format, length and the guessable-PIN rule: the same as Admin → Security
            PinService(repo, _passwords(settings), secrets.pin_pepper).set_pin(
                pin, panel_id=panel_id, length=length
            )
        except ValueError as exc:
            raise CliError(f"PIN refused: {exc}") from exc
        _audit(
            repo,
            "pin_changed",
            target=target_panel(args.panel) if args.panel else "site",
            detail={"scope": "panel" if args.panel else "site", "rotated": rotated, "length": length},
        )
    finally:
        db.close()
    print(f"PIN set for {'panel ' + repr(args.panel) if args.panel else 'the site'}")
    print(
        "note: on a running server, panels already unlocked with the old PIN stay unlocked until their "
        "elevation expires (at most 15 minutes) or the service restarts; Admin → Security → PIN ends "
        "them at once"
    )
    return EXIT_OK


def cmd_panel_pair_code(args: argparse.Namespace) -> int:
    from automation_server.audit import target_panel
    from automation_server.auth.panels import PanelAuth
    from automation_server.auth.secrets import SecretStore
    from automation_server.clock import SystemClock

    settings = _settings(args)
    code_key = SecretStore(settings.secrets_dir).pairing_code_key  # the same key as the server
    db, repo = _open(settings)
    try:
        if repo.get_panel_record(args.slug) is None:
            raise CliError(f"no panel with slug {args.slug!r}")
        code, expires_at = PanelAuth(repo, SystemClock(), code_key=code_key).issue_pairing_code(args.slug)
        _audit(
            repo,
            "pairing_code_issued",
            target=target_panel(args.slug),
            detail={"expires_at": expires_at.isoformat()},
        )
    finally:
        db.close()
    print(
        f"Pairing code for {args.slug!r}: {code}  (valid until {expires_at:%H:%M:%S} UTC; type it at /pair)"
    )
    return EXIT_OK


_SIMULATE_OPTIONS: dict[str, tuple[str, ...]] = {
    "port": ("x32", "qlcplus-ws", "qlcplus-osc", "shelly"),
    "seed": ("qlcplus", "qlcplus-ws", "qlcplus-osc"),
    "osc_port": ("qlcplus",),
    "ws_port": ("qlcplus",),
    "password_file": ("qlcplus", "qlcplus-ws", "shelly"),
    "switches": ("shelly",),
    "gm_path": ("qlcplus",),
}
"""``simulate`` option → the devices it applies to."""


def _simulate_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    """The ``serve()`` keywords of ``simulate DEVICE``; refuses options that do not apply."""
    from automation_server.simulators.qlcplus import DEMO_SHOW, show_from_seed

    device = args.device
    for option, devices in _SIMULATE_OPTIONS.items():
        if getattr(args, option) is not None and device not in devices:
            flag = "--" + option.replace("_", "-")
            raise CliError(f"{flag} does not apply to `simulate {device}`", EXIT_USAGE)
    kwargs: dict[str, Any] = {"host": args.host}
    if args.port:
        kwargs["port"] = args.port
    show = None
    if args.seed is not None:
        site, _ = _read_seed(args.seed)
        try:
            show = show_from_seed(site, gm_paths=args.gm_path)
        except ValueError as exc:
            raise CliError(f"{args.seed}: {exc}", EXIT_USAGE) from None
    elif args.gm_path is not None:
        show = replace(DEMO_SHOW, gm_paths=frozenset(args.gm_path))
    if args.password_file is not None:
        path = Path(args.password_file).expanduser().absolute()
        try:
            password = path.read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as exc:
            raise _file_error(args.password_file, path, exc, "read") from None
        if not password:
            raise CliError(f"{path} is empty")
        kwargs["password"] = password
    if device == "qlcplus":
        kwargs.update({k: v for k, v in (("osc_port", args.osc_port), ("ws_port", args.ws_port)) if v})
        if show is not None:
            kwargs["show"] = show
    elif device == "qlcplus-ws" and show is not None:
        kwargs.update(functions=dict(show.functions), types={}, username=show.username)
    elif device == "qlcplus-osc" and show is not None:
        kwargs["solo_frames"] = show.frames
    elif device == "shelly" and args.switches is not None:
        if not 1 <= args.switches <= 4:
            raise CliError("--switches must be 1-4", EXIT_USAGE)
        kwargs["switches"] = args.switches
    return kwargs


def cmd_simulate(args: argparse.Namespace) -> int:
    from automation_server.simulators import SIMULATORS

    module_name, _, attr = SIMULATORS[args.device].partition(":")
    serve: Callable[..., Any] = getattr(importlib.import_module(module_name), attr)
    kwargs = _simulate_kwargs(args)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve(**kwargs))
    return EXIT_OK


# --------------------------------------------------------------------------- parser
class _CommandParser(argparse.ArgumentParser):
    """A (sub)command parser that also takes ``--data-dir`` after the command name, so
    ``automation-server init --data-dir DIR`` works as well as ``automation-server --data-dir DIR init``.
    Nested subcommands (``seed import``) inherit the class. Unset, it leaves the global value alone."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.add_argument(
            "--data-dir", default=argparse.SUPPRESS, help="instance data directory (as before the command)"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="automation-server", description="Brand-neutral control server.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--data-dir",
        help="instance data directory (default: $AUTOMATION_DATA_DIR, $STATE_DIRECTORY, ./instance)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND", parser_class=_CommandParser)

    p = sub.add_parser("serve", help="run the server (one worker)")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--reload", action="store_true", help="development: restart on code changes")
    p.add_argument("--log-level", choices=["critical", "error", "warning", "info", "debug", "trace"])
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("init", help="create or update a data directory from an instance pack")
    p.add_argument("--from", dest="from_dir", metavar="DIR", help="instance pack, e.g. examples/demo")
    p.add_argument("--force", action="store_true", help="overwrite config.toml/seed.toml if present")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("check", help="validate config and site data offline")
    p.add_argument("--seed", type=Path, help="validate this seed file instead of the database")
    p.set_defaults(func=cmd_check)

    seed_p = sub.add_parser("seed", help="import or export the site seed (TOML)")
    seed_sub = seed_p.add_subparsers(dest="seed_command", required=True, metavar="ACTION")
    p = seed_sub.add_parser("import", help="validate and import a seed file")
    p.add_argument("file", type=Path)
    p.add_argument("--replace", action="store_true", help="replace an existing site configuration")
    p.set_defaults(func=cmd_seed_import)
    p = seed_sub.add_parser("export", help="write the site configuration as seed TOML")
    p.add_argument("file", nargs="?", help="output file (default: standard output)")
    p.set_defaults(func=cmd_seed_export)

    user_p = sub.add_parser("user", help="manage admin console users")
    user_sub = user_p.add_subparsers(dest="user_command", required=True, metavar="ACTION")
    p = user_sub.add_parser("create", help="create a user (prompts for the password)")
    p.add_argument("username")
    p.add_argument("--role", choices=["admin", "operator"], default="operator")
    p.add_argument("--display-name")
    p.add_argument("--password-stdin", action="store_true", help="read the password from standard input")
    p.set_defaults(func=cmd_user_create)
    p = user_sub.add_parser("list", help="list users")
    p.set_defaults(func=cmd_user_list)
    p = user_sub.add_parser("passwd", help="set a new password (ends the user's sessions)")
    p.add_argument("username")
    p.add_argument("--password-stdin", action="store_true")
    p.set_defaults(func=cmd_user_passwd)
    p = user_sub.add_parser("unlock", help="re-enable a user disabled after failed logins")
    p.add_argument("username")
    p.set_defaults(func=cmd_user_unlock)
    p = user_sub.add_parser("disable", help="disable a user and end their sessions")
    p.add_argument("username")
    p.set_defaults(func=cmd_user_disable)

    pin_p = sub.add_parser("pin", help="manage the advanced-page PIN")
    pin_sub = pin_p.add_subparsers(dest="pin_command", required=True, metavar="ACTION")
    p = pin_sub.add_parser("set", help="set the site PIN (or a panel override)")
    p.add_argument("--panel", metavar="SLUG", help="set a per-panel override instead of the site PIN")
    p.add_argument("--pin-stdin", action="store_true", help="read the PIN from standard input")
    p.set_defaults(func=cmd_pin_set)

    panel_p = sub.add_parser("panel", help="panel utilities")
    panel_sub = panel_p.add_subparsers(dest="panel_command", required=True, metavar="ACTION")
    p = panel_sub.add_parser("pair-code", help="issue a one-time pairing code for a panel")
    p.add_argument("slug")
    p.set_defaults(func=cmd_panel_pair_code)

    p = sub.add_parser(
        "simulate",
        help="run a protocol simulator for manual testing",
        description="qlcplus links the OSC input and the web API into one simulated QLC+ (built from "
        "--seed: its functions, Solo Frames and Grand Master path), so a test instance pointed at "
        "127.0.0.1 can exercise a site's lighting path end to end.",
    )
    p.add_argument("device", choices=["x32", "qlcplus", "qlcplus-ws", "qlcplus-osc", "shelly"])
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, help="x32, qlcplus-ws, qlcplus-osc, shelly: the port to listen on")
    p.add_argument(
        "--seed",
        type=Path,
        metavar="FILE",
        help="qlcplus*: take the QLC+ function names, Solo Frames and Grand Master path from a site seed",
    )
    p.add_argument("--osc-port", type=int, help="qlcplus: OSC input port (default 7700)")
    p.add_argument("--ws-port", type=int, help="qlcplus: web API port (default 9999)")
    p.add_argument(
        "--password-file",
        type=Path,
        metavar="FILE",
        help="qlcplus, qlcplus-ws: web API Basic auth; shelly: digest auth (password in FILE)",
    )
    p.add_argument(
        "--gm-path",
        action="append",
        metavar="PATH",
        help="qlcplus: OSC path bound to the Grand Master (repeatable; default: the seed's "
        "qlcplus.osc level paths)",
    )
    p.add_argument("--switches", type=int, help="shelly: number of relay outputs (default 1)")
    p.set_defaults(func=cmd_simulate)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    os.umask(0o077)  # DB, WAL, backups, exports and secrets: owner-only
    parser = build_parser()
    args = parser.parse_args(argv)
    _warn_if_root(args)
    if args.command != "serve":
        logging.basicConfig(
            level=logging.DEBUG if args.verbose else logging.WARNING,
            format="%(levelname)s %(name)s: %(message)s",
        )
    try:
        return int(args.func(args))
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        from automation_server.auth.secrets import InsecureSecrets
        from automation_server.db.migrations import SchemaTooNew
        from automation_server.db.seed import SeedError

        if isinstance(exc, SeedError | InsecureSecrets | SchemaTooNew):
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_FAIL
        raise
