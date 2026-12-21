"""The application lifespan: build services once, start background work, tear down (architecture §4.5).

Only this lifespan runs (the mounted FastHTML app's lifespan never does), and it must run in exactly
one process — device connections are in-memory, so ``serve`` always uses one uvicorn worker.

**Bad config fails, bad data degrades.** A malformed ``config.toml`` already failed in ``Settings``. Bad
*data* (an unknown device, an unsupported capability, a bad address, a dangling reference, even a site
that cannot be loaded at all, or a first-run seed that fails validation) never stops startup:
``ControlService.load`` marks those controls broken (or starts with an empty site) and the admin
dashboard lists the problems.

DB work runs in a worker thread (``anyio.to_thread``) so the event loop stays free.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import socket
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

import anyio
from fastapi import FastAPI

from automation_server import __version__
from automation_server.audit import AuditLog
from automation_server.auth.elevation import ElevationStore, elevation_sweeper
from automation_server.auth.panels import PanelAuth
from automation_server.auth.passwords import Passwords
from automation_server.auth.pin import PinService
from automation_server.auth.secrets import SecretStore
from automation_server.auth.sessions import SessionService
from automation_server.auth.throttle import Throttle, WindowCounter
from automation_server.clock import Clock, SystemClock
from automation_server.core.controls import ControlService
from automation_server.core.schedules import Scheduler
from automation_server.core.state import StateStore
from automation_server.core.validate import ValidationReport
from automation_server.db import seed
from automation_server.db.engine import Database
from automation_server.db.repo import Repo, RepoError
from automation_server.drivers.manager import DeviceManager
from automation_server.drivers.registry import DriverRegistry, load_registry
from automation_server.live.hub import Hub
from automation_server.services import AuthServices, Services
from automation_server.settings import Settings

__all__ = [
    "Background",
    "build_id",
    "housekeeping",
    "log_validation",
    "make_lifespan",
    "nightly_panel_reload",
    "package_digest",
    "seconds_until_hour",
]

log = logging.getLogger(__name__)

BACKUPS_TO_KEEP = 14
NIGHTLY_GLOB = "app-*-nightly.db"


def build_id(settings: Settings) -> str:
    """Build id for ``/healthz`` and live snapshots: open pages reload when it changes (``live.js``).

    ``server.build_id`` when set; otherwise ``<version>+<8 hex>``, a digest of every file of the
    installed package (code, templates, JS and CSS). So each install of changed code — ``install.sh``,
    a ``git pull``, even an edited file — gets a new id without anyone bumping the version, and every
    kiosk picks up the new pages after the restart."""
    return settings.server.build_id or f"{__version__}+{package_digest()}"


@functools.cache
def package_digest() -> str:
    """The first 8 hex characters of a SHA-256 over the package's files (paths and contents)."""
    root = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()[:8]


def seconds_until_hour(clock: Clock, hour: int) -> float:
    """Seconds from now until the next ``hour``:00 local time (the server's time zone)."""
    now = clock.now().astimezone()
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


async def nightly_panel_reload(
    hub: Hub,
    elevations: ElevationStore,
    clock: Clock,
    *,
    hour: int,
    retry_s: float = 300.0,
    retries: int = 24,
) -> None:
    """Once a day at ``hour`` (local), tell every open kiosk page to reload (architecture §14.3).

    Long-lived kiosk pages creep in memory, and the 400-day ``as_panel`` cookie slides only on page
    loads: a kiosk that is never rebooted or updated would otherwise lose its pairing after 400 days.
    A page with a live PIN elevation (someone is using the advanced page) is skipped and tried again
    every ``retry_s`` (up to ``retries`` times); pages that already reloaded are not reloaded again."""
    while True:
        await clock.sleep(seconds_until_hour(clock, hour))
        started = clock.time()

        def elevated(conn: Any) -> bool:
            return conn.elev_hash is not None and elevations.is_active_hash(conn.elev_hash)

        reloaded, skipped = hub.reload_panels_connected_before(started, skip=elevated)
        total = reloaded
        for _ in range(retries):
            if not skipped:
                break
            await clock.sleep(retry_s)
            reloaded, skipped = hub.reload_panels_connected_before(started, skip=elevated)
            total += reloaded
        log.info(
            "nightly reload: %d kiosk page(s) reloaded, %d skipped (advanced page in use)", total, skipped
        )
        await clock.sleep(3600.0)  # never twice in the same hour (a clock step back)


class Background:
    """Owns long-running tasks; logs crashes; cancels everything on shutdown.

    Cancelling a task does not stop a worker thread it is waiting on (``anyio.to_thread``), and the
    lifespan closes the database right after :meth:`cancel_all`. A task that does DB work in a thread
    therefore shields it and finishes the step in flight when cancelled (:func:`housekeeping`,
    ``AuditLog.run``, the control-memory writes of ``ControlService``)."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[Any]] = set()

    def spawn(self, coro: Coroutine[Any, Any, Any], *, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._done)
        return task

    def _done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.error("background task %s crashed", task.get_name(), exc_info=exc)

    async def cancel_all(self, grace_s: float = 5.0) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=grace_s)
        self._tasks.clear()


def log_validation(report: ValidationReport) -> None:
    for issue in report.errors:
        log.error("config: %s", issue.message)
    for issue in report.warnings:
        log.warning("config: %s", issue.message)


def _prune_backups(backup_dir: Path, keep: int = BACKUPS_TO_KEEP) -> int:
    backups = sorted(backup_dir.glob("app-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in backups[keep:]:
        old.unlink(missing_ok=True)
    return max(0, len(backups) - keep)


def _last_nightly_backup(backup_dir: Path) -> float | None:
    """Wall-clock mtime of the newest nightly backup, or None."""
    times = [p.stat().st_mtime for p in backup_dir.glob(NIGHTLY_GLOB)] if backup_dir.is_dir() else []
    return max(times, default=None)


async def housekeeping(
    repo: Repo,
    db: Database,
    clock: Clock,
    *,
    backup_dir: Path,
    sessions: SessionService | None = None,
    interval_s: float = 3600.0,
    backup_every_s: float = 24 * 3600.0,
    first_delay_s: float = 60.0,
) -> None:
    """Hourly: purge expired sessions and pairing codes, prune the audit log; daily: back up the DB.

    With ``sessions`` (the app passes ``auth.sessions``) the purge also removes sessions that are past
    the **idle** timeout, not only the absolute one (``SessionService.purge_expired``); such rows can
    never authenticate again, so keeping them only clutters Admin → Users → Sessions.

    The first pass runs ``first_delay_s`` after startup. "Daily" is measured from the newest
    ``backups/app-*-nightly.db`` on disk, not from process start, so a server restarted more often than
    once a day (updates, power cuts, a crash loop) still gets its nightly backup.

    **Shutdown.** Each pass runs every DB step in a worker thread, and cancelling a task never stops a
    worker thread (it only abandons the wait). So a pass is shielded: when this task is cancelled
    mid-pass it lets the step in flight finish, skips the rest, and only then ends cancelled — the
    lifespan closes the database right after ``Background.cancel_all``, which must never happen while
    a housekeeping thread still holds a connection.
    """
    delay = first_delay_s
    while True:
        await clock.sleep(delay)
        delay = interval_s
        stop = asyncio.Event()
        run = asyncio.ensure_future(
            _housekeeping_pass(
                repo,
                db,
                clock,
                backup_dir=backup_dir,
                sessions=sessions,
                backup_every_s=backup_every_s,
                stop=stop,
            )
        )
        try:
            await asyncio.shield(run)
        except asyncio.CancelledError:
            stop.set()
            await asyncio.gather(run, return_exceptions=True)
            raise


async def _housekeeping_pass(
    repo: Repo,
    db: Database,
    clock: Clock,
    *,
    backup_dir: Path,
    sessions: SessionService | None,
    backup_every_s: float,
    stop: asyncio.Event,
) -> None:
    """One housekeeping pass; checks ``stop`` before every worker-thread step (see :func:`housekeeping`)."""

    async def step(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if stop.is_set():
            raise _Stopped
        return await anyio.to_thread.run_sync(partial(fn, *args, **kwargs))

    try:
        retention = int(await step(repo.get_setting, "audit.retention_days"))
        now = clock.now()
        if sessions is not None:
            await step(sessions.purge_expired)
        else:
            await step(repo.delete_expired_sessions, now=now)
        await step(repo.delete_expired_pairing_codes, now=now)
        await step(repo.prune_audit, older_than=now - timedelta(days=retention))
        last = await step(_last_nightly_backup, backup_dir)
        if last is None or clock.time() - last >= backup_every_s or last > clock.time() + 60:
            stamp = now.strftime("%Y%m%dT%H%M%SZ")
            await step(db.backup_to, backup_dir / f"app-{stamp}-nightly.db")
            await step(_prune_backups, backup_dir)
    except _Stopped:
        log.info("housekeeping pass stopped for shutdown")
    except Exception:
        log.exception("housekeeping failed")


class _Stopped(Exception):
    """Shutdown began during a housekeeping pass: skip its remaining steps."""


def _open_database(
    settings: Settings, clock: Clock, registry: DriverRegistry, secrets: SecretStore
) -> tuple[Database, Repo]:
    db = Database(settings.db_path)
    result = db.migrate(backup_dir=settings.backup_dir)
    if result.changed:
        log.info(
            "database at schema v%d (%s)", result.to_version, "created" if result.created else "migrated"
        )
    repo = Repo(db, clock=clock)
    if settings.seed.import_on_first_run and repo.is_empty() and settings.seed_path.exists():
        try:
            site = seed.import_file(repo, settings.seed_path, registry=registry, secrets=secrets)
        except (seed.SeedError, RepoError) as exc:  # bad data degrades: start empty, say why
            log.error("first-run seed %s was not imported: %s", settings.seed_path, exc)
        else:
            log.info(
                "imported seed %s: %d devices, %d controls, %d panels",
                settings.seed_path,
                len(site.devices),
                len(site.controls),
                len(site.panels),
            )
    return db, repo


def _first_run_setup(settings: Settings, secrets: SecretStore, repo: Repo) -> None:
    if repo.count_users() > 0:
        if secrets.consume_setup_token():  # never leave a usable token once an account exists
            log.info("removed the first-run setup token: users exist")
        return
    if not settings.security.setup_page:
        return
    if secrets.setup_token() is None:
        secrets.create_setup_token()
    log.warning(
        "First-run setup: open http://%s:%d/setup and paste the token from %s "
        "(or run `automation-server user create <name> --role admin`)",
        reachable_host(settings.server.host),
        settings.server.port,
        secrets.setup_token_path(),
    )


def reachable_host(host: str) -> str:
    """A host name to put in a URL for people on other machines: the configured host, or for a
    wildcard bind (``0.0.0.0`` / ``::``) this machine's primary address (else its host name)."""
    if host not in ("0.0.0.0", "::", ""):  # noqa: S104 - recognising a wildcard bind, not binding
        return f"[{host}]" if ":" in host else host
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # no packet is sent: this only picks the outgoing interface
            address = probe.getsockname()[0]
        if address and not address.startswith("0."):
            return address
    except OSError:
        pass
    return socket.gethostname() or "localhost"


def _revoke_listener(auth: AuthServices, hub: Hub, bg: Background) -> Callable[[str], None]:
    """``PanelAuth`` revoke listener: end the kiosk's elevations and close its sockets with 4401.

    Revocation runs in DB code, often in a worker thread, so the work is handed to the event loop."""
    loop = asyncio.get_running_loop()

    def on_loop(token_id: str) -> None:
        for elev_hash in auth.elevations.end_holder(f"token:{token_id}"):
            hub.publish_elevation_end(elev_hash)
        bg.spawn(hub.close_token(token_id), name=f"revoke:{token_id}")

    def listener(token_id: str) -> None:
        loop.call_soon_threadsafe(on_loop, token_id)

    return listener


def make_lifespan(
    settings: Settings, secrets: SecretStore, *, clock: Clock | None = None
) -> Callable[[FastAPI], AbstractAsyncContextManager[dict[str, Any]]]:
    """The FastAPI lifespan for :func:`automation_server.app.create_app`."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[dict[str, Any]]:
        clk = clock or SystemClock()
        registry = load_registry()
        db, repo = await anyio.to_thread.run_sync(_open_database, settings, clk, registry, secrets)
        await anyio.to_thread.run_sync(_first_run_setup, settings, secrets, repo)
        site_settings = await anyio.to_thread.run_sync(repo.get_settings)

        audit = AuditLog(repo, clk)
        hub = Hub(clk)
        audit.add_listener(hub.publish_audit)
        store = StateStore(clk)
        devices = DeviceManager(registry, secrets, clk)
        controls = ControlService(repo, devices, store, hub, audit, clk)
        report = await controls.load()  # DB read in a worker thread, apply on the loop; never raises
        log_validation(report)

        passwords = Passwords(
            settings.security.argon2_profile, min_length=settings.security.password_min_length
        )
        auth = AuthServices(
            passwords=passwords,
            sessions=SessionService(
                repo,
                clk,
                idle_minutes=settings.security.session_idle_minutes,
                absolute_hours=settings.security.session_absolute_hours,
                key=secrets.login_key,
            ),
            login_throttle=Throttle(clk, free=4, base_s=1.0, cap_s=900.0),
            pin_throttle=Throttle(clk, base_s=30.0, cap_s=900.0),
            pair_throttle=Throttle(clk, free=4, base_s=1.0, cap_s=900.0),
            pin_failures=WindowCounter(clk, window_s=3600.0),
            pins=PinService(repo, passwords, secrets.pin_pepper),
            elevations=ElevationStore(clk),
            panels=PanelAuth(repo, clk, code_key=secrets.pairing_code_key),
        )
        auth.apply_settings(site_settings)  # DB settings are live: savers call this again

        await devices.start_all(sink=controls.on_driver_event)  # non-blocking; drivers reconnect alone
        bg = Background()
        bg.spawn(controls.run(), name="controls")
        scheduler = Scheduler(repo, controls, audit, clk)
        await scheduler.reload()
        bg.spawn(scheduler.run(), name="scheduler")
        bg.spawn(audit.run(), name="audit")
        bg.spawn(elevation_sweeper(auth.elevations, hub, clk), name="elevation-sweeper")
        bg.spawn(
            housekeeping(repo, db, clk, backup_dir=settings.backup_dir, sessions=auth.sessions),
            name="housekeeping",
        )
        if settings.server.panel_reload_hour is not None:
            bg.spawn(
                nightly_panel_reload(hub, auth.elevations, clk, hour=settings.server.panel_reload_hour),
                name="nightly-reload",
            )
        auth.panels.add_revoke_listener(_revoke_listener(auth, hub, bg))

        svc = Services(
            settings=settings,
            secrets=secrets,
            clock=clk,
            db=db,
            repo=repo,
            store=store,
            hub=hub,
            devices=devices,
            controls=controls,
            audit=audit,
            auth=auth,
            build=build_id(settings),
            started_at=clk.time(),
            started_monotonic=clk.monotonic(),
            scheduler=scheduler,
        )
        log.info("automation-server %s started (data dir %s)", svc.build, settings.data_dir)
        try:
            yield {"services": svc}
        finally:
            await hub.close_all()  # 1012: clients reconnect
            await bg.cancel_all()
            await devices.stop_all()
            await audit.drain()
            db.close()
            log.info("automation-server stopped")

    return lifespan
