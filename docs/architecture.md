# Automation Server: v1 architecture

- **Date:** 2026-10-18
- **Status:** proposed. This is the build plan for v1. Section 16 lists the decisions that are the owner's call. A completeness review is at the end ("Critic review"). Its clear-cut fixes are already applied in the body, and the rest is listed there for the owner.
- **Scope:** a brand-neutral control server. The first deployment is a gym: lighting presets and volume on wall-mounted SBC kiosks, an admin console with login, and a PIN-gated advanced page. It drives QLC+ and a Behringer X32 directly. A show-controller adapter can be added later without touching the UI. `examples/sample-site` is a fictional worked example of such a site.
- **Inputs:** the four fact-checked research notes in `docs/research/`. Claims marked unverified there stay unverified here and are flagged. New claims were checked in a scratch spike on Python 3.13.11 (Appendix A).

**Citation keys used throughout**

| Key | Source |
|---|---|
| `[FH §n]` | `docs/research/fasthtml-fastapi.md` |
| `[QLC §n]` | `docs/research/qlcplus.md` |
| `[X32 §n]` | `docs/research/x32-osc.md` |
| `[SEC §n]` | `docs/research/security-kiosk-theming.md` |
| `[SPIKE]` | verification run for this document (Appendix A) |
| `core.py:N` | `fasthtml/core.py` in python-fasthtml 0.14.13 (`site-packages`) |

**UNVERIFIED** means no primary source or test settled the point. Section 17 collects the items to confirm on the real hardware.

---

## 0. Decisions at a glance

| Area | v1 decision | Basis |
|---|---|---|
| Runtime | Python ≥ 3.13 (as in `pyproject.toml`), uv, one uvicorn worker, asyncio | `.python-version`; all research prototypes pass on 3.13.11 `[SPIKE]`; one worker because device sessions are in-process `[FH §10.2]` |
| Web wiring | FastAPI is the outer app: lifespan, middleware, `/api/v1`, JSON WebSockets, static files. FastHTML is mounted at `/`, **last**, with `sess_cls=None`, `default_hdrs=False`, `canonical=False` and an explicit `secret_key`. Never call `fast_app()`. | Option A′ `[FH §10.5]`; static-route traversal bug `[FH §6]` |
| Realtime | One JSON WebSocket protocol (`/ws/panel/{slug}`, `/ws/admin`) on FastAPI routes, with a small vanilla-JS `LiveSocket` client. The htmx ws extension is not used. | htmx-ext-ws replays queued commands and backs off up to 64 s `[SEC §3.5]`; JSON suits future clients `[FH §7]` |
| Panel UI | Server-rendered FastHTML page plus ES modules, no build step and no CDN. htmx 2.0.11 is vendored for admin pages only. | `[FH §4]`, `[SEC §0]` |
| Devices | `Driver` protocol, plus drivers `x32.osc`, `qlcplus.osc`, `qlcplus.ws` and `sim`. A `show.conductor` slot is reserved. | `[X32 §9]`, `[QLC §5]` |
| QLC+ transport | **Both transports are built.** The sample-site seed sends commands over **OSC**, as the owner asked, using the `/show/look/<slug>` path convention that a show controller can also fire. It reads state back over the **QLC+ WebSocket API**, using binding roles. Open decision 1. | `[QLC §4]` recommends WS; OSC keeps the show file drivable by a show controller, with WS as a read-back side channel |
| Control model | Device → Control (`scene_group`, `level`, `mute`) → Option → Binding (`role`: `both` / `command` / `feedback`, `min`/`max`) → Panel placements in the `main` or `advanced` section, with a per-placement `max_level` cap | design (§6) |
| State | An in-memory `StateStore` is fed by driver events. Updates are optimistic (status `pending`) and reconciled to `confirmed`, `assumed` or `error`. All panels receive pushes. | `[X32 §7.1]`, `[SEC §3.8]` |
| Persistence | `config.toml` and env vars hold instance settings and branding. SQLite (SQLModel, WAL) holds users, sessions, devices, controls, panels, settings and the audit log. Seed TOML is imported on first run. | `[FH §11]`, `[SEC §5]`; WAL and foreign keys checked `[SPIKE]` |
| Auth | `pwdlib[argon2]`, a server-side session table behind a signed `sid` cookie, Origin/Sec-Fetch-Site CSRF middleware, TrustedHost, backoff throttles, and a CLI-first admin bootstrap. The PIN is peppered. Elevation lives on the server and is bound to **one panel and one browser** (an `as_elev` cookie), not to the panel slug alone (§9.5). Panels are paired with a revocable cookie. | `[SEC §1–2]`; critic review C2 |
| Theming | CSS tokens with `light-dark()`. Kiosk pages (`/panel/{slug}`, `/panel/{slug}/advanced`) render the **panel's stored theme** (dark by default; changed from the advanced page or admin). Every other page renders from the `as_theme_app` cookie and defaults to system. No inline script is needed. | `[SEC §4]`, `[FH §9]`; critic review C9 |
| White-label | Brand-neutral code. The brand lives in `$AUTOMATION_DATA_DIR`. A CI test fails if an org name appears in `src/`. | `[SEC §5]` |
| Ops | systemd with `StateDirectory=`, a Pi OS labwc + Chromium kiosk with a persistent profile, and GitHub Actions running `uv` and `ruff` and `pytest`. | `[SEC §3, §5]` |

---

## 1. Goals, non-goals, constraints

**v1 goals**

1. A wall panel controls lighting presets, master volume and mute with one touch. It shows the real device state, including changes made at the desk.
2. A PIN on the panel opens extra controls for the same panel: zone faders, brightness, and a higher volume cap.
3. The admin console manages panels, controls, devices, users, the PIN and the audit log, and shows live health.
4. Another organization can reuse the system by supplying a different data directory, with no code changes.
5. The system runs on an isolated site LAN with no internet. Nothing loads from a CDN at runtime.

**Non-goals for v1:** schedules (built in v1.1: `core.schedules`) and macros (v1.1), API tokens for third parties (the schema slot is reserved), X32 meters, HTTPS termination (it is a config switch; see open decision 9), multi-site support, and a show-controller adapter (it needs a control API on the controller's side).

**Constraints that drive the design**

- **One process.** Device connections live in memory, and `--workers 2` would run the lifespan twice `[FH §10.2]`.
- **UDP devices give weak guarantees.** The X32 does not echo a client's own writes, and it serves at most four `/xremote` clients `[X32 §4.1]`. QLC+ OSC input is one-way and has no acknowledgement `[QLC §3]`.
- **Kiosks run unattended.** They need auto-reconnect, no hung UI, and no queued commands firing late `[SEC §3.5]`.

---

## 2. System context

```
                           AV VLAN (wired)                               site LAN / Wi-Fi (admins)
 ┌───────────────┐  HTTP + WS (JSON)   ┌────────────────────────────┐   HTTP (admin UI, /api/v1)
 │ Wall panel SBC├────────────────────►│ automation-server (1 proc) │◄──────────────── laptops/phones
 │ Chromium kiosk│◄────────────────────┤ FastAPI + FastHTML, SQLite │
 └───────────────┘   state pushes      └──┬───────────┬──────────┬──┘
   (one per wall)                         │UDP 10023  │UDP 7700  │WS 9999 (read-back)
                                          ▼           ▼          ▼
                                     ┌────────┐   ┌─────────────────┐
                                     │  X32   │   │ QLC+ (light PC) │──DMX──► fixtures
                                     └────────┘   └─────────────────┘
                     future: a show controller's LAN control API (§5.6)
```

| Flow | Port and protocol | Notes |
|---|---|---|
| Kiosk/admin → server | TCP 8000, HTTP and WS (configurable; 80 with `CAP_NET_BIND_SERVICE`) | Plain HTTP on the AV VLAN in v1 (open decision 9) |
| Server ↔ X32 | UDP 10023, one socket for send and receive | The console replies to the sender's port `[X32 §2]` |
| Server → QLC+ OSC input | UDP 7700 + (universe − 1) | `[QLC §3]` |
| QLC+ → server, OSC feedback (optional) | UDP 9000 + (universe − 1) | Needs a feedback IP and a custom `.qxi` profile `[QLC §3]` |
| Server ↔ QLC+ web API | TCP 9999, `ws://…/qlcplusWS`, Basic auth | `[QLC §2.2]` |

---

## 3. Project layout

The package keeps its existing brand-neutral name, `automation_server` (`src/automation_server/__init__.py`, `pyproject.toml`). There are no org names in `src/` (§10.4).

```
automation-server/                       # github.com/jduncan8142/automation-server
├── pyproject.toml  uv.lock  .python-version  README.md  LICENSE (open decision 12)
├── .github/workflows/ci.yml
├── .pre-commit-config.yaml              # optional (§13)
├── docs/ architecture.md  research/  runbooks/ (install, kiosk, hardware-acceptance)
├── examples/
│   ├── sample-site/                     # neutral site pack, copied into the data dir by `automation-server init`
│   │   ├── config.toml  seed.toml (§6.6)  brand/README.md (real site packs live in their own private repos)
│   └── demo/                            # neutral brand + `sim` devices; used by CI smoke test and demos
├── deploy/
│   ├── systemd/automation-server.service
│   ├── docker/Dockerfile  compose.yaml  # optional (§14.2)
│   └── kiosk/ panel-kiosk.sh  labwc-autostart  kiosk.conf.example   # (§14.3)
├── src/automation_server/
│   ├── __init__.py                      # __version__ only
│   ├── __main__.py                      # python -m automation_server -> cli.main()
│   ├── cli.py                           # argparse: serve, init, check, user …, pin set, panel pair-code, seed …, simulate …
│   ├── app.py                           # create_app(settings) -> FastAPI (§4)
│   ├── lifespan.py                      # make_lifespan(settings); Services container
│   ├── settings.py                      # pydantic-settings: env + <data_dir>/config.toml (§8.1)
│   ├── clock.py                         # Clock protocol (monotonic/wall); FakeClock for tests
│   ├── core/                            # pure domain logic, no I/O, no web imports
│   │   ├── model.py                     # Device, Control, Option, Binding, Panel, Placement (pydantic)
│   │   ├── state.py                     # ControlState, StateStore
│   │   ├── controls.py                  # ControlService: authorize -> route to drivers -> optimistic state
│   │   ├── reconcile.py                 # driver events -> control state; confirm timers; re-assert
│   │   ├── mapping.py                   # level min/max mapping, display laws (x32_db, percent)
│   │   └── validate.py                  # binding/capability/address validation -> ValidationReport
│   ├── drivers/
│   │   ├── base.py                      # Driver Protocol, BaseDriver, Capability, events, errors (§5.1)
│   │   ├── registry.py                  # built-ins + entry points "automation_server.drivers"
│   │   ├── manager.py                   # DeviceManager: build/start/stop/restart drivers, fan events in
│   │   ├── common/  osc.py (codec: python-osc used only as encoder/decoder)  coalesce.py  backoff.py
│   │   ├── x32.py                       # x32.osc  (§5.3)
│   │   ├── qlcplus/  ws.py (qlcplus.ws)  osc.py (qlcplus.osc)  hashing.py (OSC path -> channel)  (§5.4)
│   │   ├── sim.py                       # sim (§5.5)
│   │   └── conductor.py                 # docstring-only slot for show.conductor (§5.6)
│   ├── simulators/                      # protocol-level fakes (shipped so `simulate` works on any box)
│   │   ├── x32.py  qlcplus_ws.py  qlcplus_osc.py                       # (§5.5, §12)
│   ├── live/                            # realtime layer shared by panels, admin and future clients
│   │   ├── protocol.py                  # pydantic message models (§7.6)
│   │   ├── hub.py                       # connection registry, per-connection send queues, fan-out
│   │   └── endpoints.py                 # FastAPI websocket routes /ws/panel/{slug}, /ws/admin
│   ├── db/
│   │   ├── engine.py                    # SQLite engine (WAL, foreign_keys) + backups
│   │   ├── tables.py                    # SQLModel tables (§8.4)
│   │   ├── migrations.py                # PRAGMA user_version runner
│   │   ├── repo.py                      # the only module that issues queries
│   │   └── seed.py                      # TOML import/export (tomllib / tomli-w)
│   ├── auth/
│   │   ├── passwords.py  sessions.py  throttle.py  csrf.py (OriginCheckMiddleware)
│   │   ├── permissions.py  pin.py  elevation.py  panels.py (pairing / allowlist / open)
│   │   └── secrets.py                   # <data_dir>/secrets/*: session_key, pin_pepper, device secrets
│   ├── audit.py                         # non-blocking audit writer (queue -> batch insert)
│   ├── api/                             # FastAPI JSON layer
│   │   ├── __init__.py                  # api_router (prefix /api/v1) + JSON 404 catch-all
│   │   ├── deps.py  schemas.py
│   │   └── routes/ status.py controls.py devices.py panels.py
│   ├── web/                             # FastHTML layer (named "web" to avoid confusion with "ui" tokens)
│   │   ├── app.py                       # create_web(settings) -> FastHTML(...)
│   │   ├── beforeware.py                # theme, user auth, panel auth
│   │   ├── brand.py                     # /brand/theme.css + manifest generation
│   │   ├── components/ layout.py controls.py keypad.py toggles.py icons.py toasts.py tables.py forms.py
│   │   └── pages/ home.py login.py setup.py kiosk.py pair.py panel.py advanced.py admin/*.py
│   └── static/                          # shipped in the wheel (uv_build includes package files) [SPIKE]
│       ├── css/ tokens.css base.css components.css panel.css admin.css
│       ├── js/ live.js panel.js fader.js tiles.js keypad.js idle.js theme.js guard.js admin.js
│       ├── vendor/ htmx-2.0.11.min.js
│       ├── fonts/ InterVariable.woff2 + LICENSE        # neutral default font (OFL; check license file when vendoring)
│       └── icons/ sprite.svg + LICENSE                 # Lucide subset (ISC; check when vendoring)
└── tests/  (§12)
```

**Dependency rules.** `core/` and `drivers/` import nothing from `api/`, `web/` or `live/`. The web layers call `core.ControlService` and `Repo`, never a driver directly. Only `db/repo.py` writes SQL.

**`pyproject.toml` changes**

| Change | Why |
|---|---|
| Replace `argon2-cffi` with `pwdlib[argon2]` (0.3.1, MIT; pulls in argon2-cffi) | `verify_and_update()` migrates hashes when parameters change `[SEC §1.1]`; checked on 3.13 `[SPIKE]` |
| Add `sqlmodel` (0.0.48, MIT) and `tomli-w` (1.2.0, MIT) | Persistence `[FH §11]`; seed export (round trip checked `[SPIKE]`) |
| `[project.scripts] automation-server = "automation_server.cli:main"` | Real CLI |
| Fill in `description` | It is still the uv placeholder |
| Dev group: keep `httpx`, `pytest`, `pytest-asyncio`, `ruff`; optionally add `pytest-cov` | §13 |

Keep `python-fasthtml`, `fastapi`, `uvicorn[standard]`, `pydantic-settings`, `python-osc` and `websockets`. python-fasthtml depends on `httpx2`, not `httpx` `[FH §1.2]`.

---

## 4. App wiring

### 4.1 `create_app`

```python
# app.py  (explicit imports only; never `from fasthtml.common import *` here [FH §10.4])
def create_app(settings: Settings | None = None) -> FastAPI:     # also the uvicorn factory (§14.1)
    settings = settings or Settings()
    secrets = SecretStore(settings.secrets_dir); secrets.ensure()  # sync; the middleware needs the key now
    app = FastAPI(title=settings.brand.product_name, version=__version__,
                  lifespan=make_lifespan(settings, secrets),
                  docs_url=None, openapi_url=None, redoc_url=None)   # built-in docs load Swagger from
    # jsDelivr and use an inline <script> (fastapi/openapi/docs.py:79,92,164-167): no CDN, CSP-safe.
    app.include_router(api_router)                       # /api/v1/... (+ admin-gated GET /api/openapi.json)
    app.add_api_route("/api/{rest:path}", api_404, methods=[...], include_in_schema=False)  # JSON 404 [FH §10.4]
    app.include_router(live_router)                      # /ws/panel/{slug}, /ws/admin
    app.add_api_route("/healthz", healthz)               # unauthenticated liveness + build id
    app.add_api_route("/brand/theme.css", brand_css)     # generated from config (§10.3)
    app.add_api_route("/manifest.webmanifest", manifest)
    app.mount("/static", StaticFiles(packages=[("automation_server", "static")]), name="static")
    app.mount("/brand", StaticFiles(directory=settings.brand_dir, check_dir=False), name="brand")
    # middleware: the LAST one added is the OUTERMOST [SEC §1.2]
    app.add_middleware(SessionMiddleware, secret_key=secrets.session_key,
                       session_cookie="__Host-as_session" if settings.server.https else "as_session",
                       max_age=settings.security.session_absolute_hours * 3600,
                       same_site="lax", https_only=settings.server.https)
    app.add_middleware(OriginCheckMiddleware, trusted_origins=settings.server.trusted_origins)  # CSRF + CSWSH
    app.add_middleware(SecurityHeadersMiddleware)          # CSP etc. (§9.7)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.server.allowed_hosts)  # DNS rebinding
    app.mount("/", create_web(settings), name="web")      # MUST be the last route [FH §10.4]
    return app
```

Spike results `[SPIKE]`:

- FastAPI WebSocket routes registered **before** the mount work.
- WebSocket routes added **after** the mount are shadowed. They return HTTP 403 under uvicorn.
- `websocket.state.services` and `websocket.session` are readable in those routes.
- TrustedHost rejects a foreign `Host` with a 400.
- An unknown `/api/*` path returns a JSON 404.

### 4.2 Rules the code must follow

1. **The mount goes last.** Anything registered after `app.mount("/", …)` is unreachable `[FH §10.4]` `[SPIKE]`.
2. **FastHTML routes need explicit paths and `name=`.** Every FastHTML route lives in a page module and uses `UIRouter` (`from fasthtml.core import APIRouter as UIRouter`) with an explicit path and name. A bare `@rt` inside a factory gets a `create_web_*` path `[FH §2]`.
3. **Path params need typing or `min_length=1`.** Importing fasthtml patches `{param}` to match empty segments in *every* route `[FH §10.4]`. The spike's `/ws/panel/` with an empty slug was not accepted `[SPIKE]`.
4. **Share services through lifespan state, never `app.state`.** Inside the mount, `req.app` is the FastHTML app `[FH §10.2]`. Both layers use `conn.state.services` through a single `services(conn)` helper.
5. **Read secrets explicitly from the form.** For `password` and `pin`, call `await req.form()`. FastHTML would otherwise fill such params from cookies, headers or the query string `[FH §2]` `[SEC §7]`. Don't name params with prefixes of `request`/`session` (`r`, `s`) `[FH §2]`.
6. **`after` hooks are sync only** `[FH §1.1]`. Beforeware may be sync: FastHTML runs sync `before` functions in a threadpool through `_wrap_call` → `_handle` (`core.py:330-331, 541-544, 766`), so a DB lookup there does not block the loop.
7. **Authorize WebSockets inside the handler.** Beforeware never runs on WebSockets `[FH §7]`. Accept first, then send an error frame and close with 4401/4403. A close sent *before* accept becomes an HTTP 403, and the browser then sees 1006 `[SEC §1.3]`. The spike confirmed both behaviours under uvicorn `[SPIKE]`.
8. **Keep authorizing after the handshake.** A socket outlives the credential it opened with. Sockets opened with a user session are re-checked against the `sessions` table every 60 s and closed with 4401 at once on logout, session kill, password change or user disable. Panel sockets close on token revoke (§9.6). Elevation is checked on **every** advanced command, never cached on the connection (§9.5).

### 4.3 Route map

| Path | Layer | Access | Purpose |
|---|---|---|---|
| `GET /healthz` | FastAPI | anyone | `{"ok":true,"build":…}`. The kiosk launcher waits on it `[SEC §3.2]`. |
| `GET /api/openapi.json` | FastAPI | admin session | OpenAPI schema, from a custom route that returns `app.openapi()`. There is no Swagger UI (§4.1); `/api/docs` is a JSON 404. A dev-only Swagger page (vendored assets, a relaxed CSP for that path only) is deferred; v1 has no setting for it. |
| `/api/v1/…` | FastAPI | user session + permission | §4.4 |
| `WS /ws/panel/{slug}` | FastAPI | panel credential for that slug, or a user session | Live protocol (§7.6) |
| `WS /ws/admin` | FastAPI | user session (`status.view`) | Live health, state, presence and audit tail |
| `/static/…`, `/brand/…`, `/brand/theme.css`, `/manifest.webmanifest` | FastAPI | anyone | Assets |
| `/` | FastHTML | anyone | Goes to `/admin` with a session, otherwise `/login` |
| `/login`, `POST /logout` | FastHTML | anyone | §9.1 |
| `/setup` | FastHTML | only while there are zero users, plus a one-time token | §9.3 |
| `/kiosk` | FastHTML | anyone | **Kiosk autostart URL.** Goes to `/panel/{slug}` when the panel credential resolves (pairing cookie, or allowlisted IP), otherwise to `/pair`. In `open` mode there is no credential, so it uses `/kiosk?panel=<slug>` (the slug is not a secret), or the only panel if exactly one exists. |
| `/pair`, `POST /pair` | FastHTML | anyone (throttled per IP **and** globally, §9.6) | Pairing keypad (§9.6) |
| `/panel/{slug}` | FastHTML | panel credential for the slug, a user with `panel.use`, or anyone when the panel is in `open` mode | Main panel |
| `/panel/{slug}/advanced` | FastHTML | panel credential (none needed in `open` mode) **plus** a live elevation bound to this browser (`as_elev`, §9.5), or a user with `panel.advanced` | Advanced page |
| `POST /panel/{slug}/pin`, `POST /panel/{slug}/lock` | FastHTML | panel credential (in `open` mode: anyone, throttled per IP) | Elevation start and end; `pin` sets `as_elev`, `lock` clears it |
| `POST /panel/{slug}/theme` | FastHTML | elevated browser for this panel, or a user with `config.edit` | Sets the panel's stored theme (§10.2), audited; pushes `theme` to the panel's sockets |
| `/admin/…` | FastHTML | user session + permission | §11.5 |

### 4.4 JSON API (v1)

`/api/v1` is for the admin UI's live parts, for tests and for future integrations.

| Method and path | Permission | Notes |
|---|---|---|
| `GET /status` | `status.view` | Build, uptime, device health, online panels |
| `GET /controls`, `GET /controls/{control_id}` | `status.view` | Definitions plus current `ControlState` |
| `POST /controls/{control_id}/actions` `{op, value}` | `controls.operate` | Same path as panel commands. Returns the ack and state. |
| `GET /devices`, `GET /devices/{id}/discover`, `POST /devices/{id}/restart` | `status.view` / `config.edit` | Discovery lists QLC+ functions and X32 names |
| `GET /panels` | `status.view` | Includes presence |

Mutations require `Content-Type: application/json`. That is a non-safelisted header, so it is backed by CORS preflight `[SEC §1.3]`. API tokens get a reserved table (`api_tokens`) and ship in v1.1.

### 4.5 Lifespan

```python
def make_lifespan(settings: Settings, secrets: SecretStore):    # secrets: session_key, pin_pepper (0600)
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[dict[str, Any]]:
        clock = SystemClock()
        db = Database(settings.db_path); db.migrate(backup_dir=settings.backup_dir)   # §8.5
        repo = Repo(db)
        if repo.is_empty() and settings.seed_path.exists():
            seed.import_file(repo, settings.seed_path)                          # first run only
        audit = AuditLog(repo); hub = Hub(); store = StateStore(clock)
        devices = DeviceManager(load_registry(), secrets, clock)
        controls = ControlService(repo, devices, store, hub, audit, clock)
        report = controls.load()       # build model + reverse index; never raises for bad *data*:
        log_validation(report)         #   broken bindings disable that control and show in admin
        await devices.start_all(sink=controls.on_driver_event)   # non-blocking; drivers reconnect on their own
        bg = Background()              # created tasks, cancelled on exit
        bg.spawn(controls.run())                    # event pump + confirm timers + re-assert
        bg.spawn(elevation_sweeper(...)); bg.spawn(audit.run()); bg.spawn(housekeeping(repo, clock))
        services = Services(settings, repo, controls, store, hub, devices, audit, auth=AuthServices(...))
        try:
            yield {"services": services}          # -> request.state.services / websocket.state.services
        finally:
            await hub.close_all(code=1012)        # 1012 = service restart; the LiveSocket reconnects [SEC §3.5]
            await bg.cancel_all(); await devices.stop_all(); await audit.flush(); db.close()
    return lifespan
```

- **Only this lifespan runs.** The mounted FastHTML app's lifespan never runs `[FH §10.2]`.
- **Bad config fails, bad data degrades.** A malformed `config.toml` is a pydantic error and stops startup. Bad *data* (an unknown device, an unsupported capability, a bad address) never prevents the server from starting. Wall panels must come up even if one binding is wrong. `automation-server check` runs the same validation offline and exits non-zero.

---

## 5. Device drivers

### 5.1 Interface

```python
# drivers/base.py
class Capability(enum.Flag):
    RECALL = enum.auto()      # fire a scene / look / preset
    LEVEL = enum.auto()       # set a normalized 0..1 level
    MUTE = enum.auto()        # set a mute (True = muted, whatever the device's polarity)
    READ = enum.auto()        # read a point on demand
    SUBSCRIBE = enum.auto()   # device pushes changes, including those made by others
    HEALTH = enum.auto()      # can tell online from offline
    DISCOVER = enum.auto()    # can list its own points for the admin UI

class AddressKind(enum.StrEnum): RECALL = "recall"; LEVEL = "level"; MUTE = "mute"
class Health(enum.StrEnum):
    ONLINE = "online"; DEGRADED = "degraded"; OFFLINE = "offline"
    UNKNOWN = "unknown"; DISABLED = "disabled"; ERROR = "error"   # ERROR = misconfigured (bad creds, bad config)

@dataclass(frozen=True, slots=True)
class DeviceHealth: status: Health; detail: str = ""; last_seen: float | None = None

@dataclass(frozen=True, slots=True)
class PointEvent:                      # "this address now has this value"
    device_id: str
    address: str
    value: float | bool | None         # level 0..1, mute bool, recall: True=active / False=inactive
    confirmed: bool                    # reported by the device (push, reply, poll), not assumed
@dataclass(frozen=True, slots=True)
class HealthEvent: device_id: str; health: DeviceHealth
DriverEvent = PointEvent | HealthEvent
Sink = Callable[[DriverEvent], None]   # MUST be O(1) and non-blocking (queue.put_nowait) [QLC §5.2]

class DeviceUnavailable(Exception): ...   # the driver knows the command would be lost (e.g. WS down)
class RecallIncomplete(Exception): ...    # .started, .unstopped: the look started, some group members may still run
class InvalidAddress(ValueError): ...
class NotSupported(Exception): ...

@runtime_checkable
class Driver(Protocol):
    kind: ClassVar[str]                       # "x32.osc"
    config_model: ClassVar[type[BaseModel]]   # validates the device row's config JSON
    device_id: str
    @property
    def capabilities(self) -> Capability: ...       # may depend on config (e.g. OSC feedback on/off)
    def check_address(self, address: str, kind: AddressKind) -> None: ...   # pure; raises InvalidAddress
    async def start(self, sink: Sink) -> None: ...  # spawn tasks; NEVER wait for the device to answer
    async def stop(self) -> None: ...
    def health(self) -> DeviceHealth: ...
    def watch(self, points: Mapping[str, AddressKind]) -> None: ...   # what to resync / poll / report
    async def recall(self, address: str, *, group: Sequence[str] = ()) -> None: ...  # group = sibling options
    async def set_level(self, address: str, value: float) -> None: ...
    async def set_mute(self, address: str, muted: bool) -> None: ...
    async def read(self, address: str) -> PointEvent | None: ...
    async def discover(self) -> list[DiscoveredPoint]: ...
```

`BaseDriver` supplies the defaults: unsupported operations raise `NotSupported`, plus `_emit()`, `_set_health()` (which emits a `HealthEvent` only on change) and task bookkeeping. A spike version of the protocol passes a `runtime_checkable` `isinstance` check `[SPIKE]`.

**Optional scene-group hints** (read with `getattr`, so a plug-in driver without them gets the safe default):

| Hint | Default | Meaning | Set by |
|---|---|---|---|
| `can_confirm(address)` | `True` | Whether a command to `address` is ever confirmed (§7.3 step 5) | `qlcplus.ws` (`gm` is write-only), `qlcplus.osc` (only with a feedback listener) |
| `idempotent_recall` | `False` | Recalling the look that is already active is harmless and stops the group's other members again, so the main screen may **re-apply** it (§7.3) | `qlcplus.ws` (starting a running function is a no-op `[QLC §2.8]`), `sim` (configurable: `idempotent_recall = false` models a toggle path). Not `qlcplus.osc` (a second Toggle pulse turns the look off) and not `x32.osc` (a scene load resets the console) |
| `command_points(points)` | stores them | After every `watch()`, the service passes every address the driver is sent commands at (`{address: kind}`, broken controls included), so a driver can check them before a show | `qlcplus.ws` (resolves command-only looks at connect; drops owed stops for unbound addresses) |
| `recall_group_note` | `""` | The driver ignores `group`; the text says how exclusivity must be set up on the device. The validator shows it once per scene group (§6.4) | `qlcplus.osc` (every look, hidden ones included, a Toggle button in one Solo Frame) |

**Incomplete recalls.** `DeviceUnavailable` means *nothing was sent*. A recall that started the target but may have left other group members running raises `RecallIncomplete(started=True, unstopped=[addresses])` after sending everything it could. The service treats it as "sent but incomplete" (§7.3).

**Contract every driver honours**

- **Normalized values.** Levels are 0..1 at the API; the driver converts to native units (X32 1024-step float, QLC+ 0..255). Mute is `True` = muted; the driver handles polarity. Recall points report `True` while active.
- **Idempotent state.** Device pushes are deduplicated in the driver and emitted only on change. The service still treats every event as absolute state, never as a delta `[QLC §5.2]`.
- **Coalesced level writes.** Each address uses a latest-value coalescer: send the first value at once, then at most one per 33–50 ms, and **always** the final value. 20–30 Hz is a recommendation, not a documented device limit (**UNVERIFIED**) `[X32 §7.3]`.
- **Own reconnects.** A driver reconnects by itself and resyncs every watched point after reconnecting `[X32 §7.2]` `[QLC §5.2]`.
- **No dangerous commands, ever.** That covers X32 `/-action/*` other than scene/snippet recall, and QLC+ `QLC+SYS`, `QLC+IO`, `QLC+CMD`, `loadProject`, `getWidgetSubIdList` and `isProjectLoaded` `[X32 §6.1]` `[QLC §2.3, §2.5]`. `check_address` is an allowlist, not a denylist.

### 5.2 Registry and manager

- `registry.py` maps `kind` to a class: `{"x32.osc", "qlcplus.ws", "qlcplus.osc", "sim"}`. It also loads `importlib.metadata.entry_points(group="automation_server.drivers")`, so a white-label deployment can add a driver (another console, say) without forking.
- `DeviceManager` builds one driver per enabled device row, validates `config_model`, resolves secrets (`env:NAME` or `file:name` under `secrets/`), and starts and stops drivers.
- `DeviceManager.restart(device_id)` serves the admin "Apply" button after a device edit. It stops the old driver, starts the new one, and has `ControlService` re-register watches.

### 5.3 `x32.osc` (Behringer X32/M32)

Productionize `docs/research/x32-osc-lab/x32lib.py` and keep its tested behaviours `[X32 §9, §11]`.

| Aspect | Design |
|---|---|
| Socket | One `asyncio` datagram endpoint with `remote_addr=(host, 10023)`. The console replies from 10023, which is inferred from sources but not observed on hardware (**UNVERIFIED** `[X32 §2, §13.10]`). Config `connected_socket = true`; `false` switches to an unconnected socket as the fallback. A connected socket only accepts datagrams from the console (loopback-tested `[X32 §2]`). The unconnected fallback **must drop any datagram whose source IP is not the console's**, so another LAN host cannot spoof state into the panels. |
| Codec | python-osc as encoder/decoder only, with explicit type tags. Reject `bool`, send faders as `,f`, and patch the `node` → `/node` reply `[X32 §8, §9]`. |
| Keepalive | Every 2 s, send `/xremote` and `/xinfo`. After 6 s of silence the device is OFFLINE. On recovery, send `/xremote` and re-GET watched points with at most 20 in flight and a 300 ms × 3 retry `[X32 §7.2]`. |
| Lease watchdog | Every 30 s, re-GET watched points. A value that changed without a push means our `/xremote` lease is not being served (perhaps more than four clients `[X32 §4.1]`). The driver then goes DEGRADED ("no live updates") and polls watched points every 2 s until pushes resume. |
| Level | Clamp, then quantize with `floor(f·1023 + 0.5)/1023` `[X32 §6.3]`. Coalesce at about 30 Hz. Cache the float32-rounded value and compare by step index, which avoids spurious change events `[X32 §9]`. |
| Own-write confirmation | The console does not echo our own SETs `[X32 §4.1]`. 250 ms after the trailing send on an address, GET it and emit `PointEvent(confirmed=True)`. The safe delay is **UNVERIFIED** (≥100–200 ms suggested `[X32 §7.1]`). |
| Mute | `…/mix/on` and `/dca/N/on` are *on* switches, so the driver sends `0` to mute `[X32 §6.2]`. `/config/mute/N` means 1 = muting `[X32 §6.1]`. Polarity is chosen by address pattern. |
| Recall | `scene:N` (0–99) is sent as `/load ,si scene N`, which replies with a status, then everything is resynced `[X32 §6.1, §7.4]`. `snippet:N` works the same way. |
| Address allowlist | `^/(ch/(0[1-9]\|[12]\d\|3[0-2])\|auxin/0[1-8]\|fxrtn/0[1-8]\|bus/(0[1-9]\|1[0-6])\|mtx/0[1-6]\|main/(st\|m))/mix/(fader\|on)$`, `^/dca/[1-8]/(fader\|on)$`, `^/config/mute/[1-6]$`, `scene:\d{1,2}`, `snippet:\d{1,2}` `[X32 §6.1]` |
| Discover | `…/config/name` for each channel, bus, DCA and matrix, so the admin can pick "DCA 1 (MICS)" |
| Capabilities | RECALL, LEVEL, MUTE, READ, SUBSCRIBE, HEALTH, DISCOVER |

### 5.4 QLC+: two transports behind one driver family

The owner asked for "QLC+ … over OSC". The QLC+ research recommends the WebSocket API instead, for confirmed state, discovery and health `[QLC §4]`. OSC paths that follow the `/show/look/<slug>` convention let a show controller fire the same buttons later, with WS used at most as a read-back side channel. v1 builds both, and **binding roles** (§6.3) let one control use OSC for commands and WS for read-back.

#### `qlcplus.osc`

| Aspect | Design |
|---|---|
| Transport | UDP to `host:port`, where port = 7700 + (universe − 1) `[QLC §3]` |
| Recall | Pulse `1.0`, wait `pulse_hold_s` (0.05), then send `0.0`, as floats. Bind these to **Toggle** buttons in a **Solo Frame** in the QLC+ Virtual Console: QLC+ provides the exclusivity, and `group` is ignored. Re-pressing a Toggle turns the look *off*, so the service never re-sends an option that is already active (§7.3). |
| Level | Send a float 0..1 to the path. QLC+ turns it into `(char)(255·f)` for a VC slider, or for the Grand Master slider's input binding `[QLC §3]`. "Values catching" on the slider can ignore input; check on the real `.qxw` (**UNVERIFIED**). |
| Feedback (optional) | `feedback_port`, e.g. 9000, binds a UDP listener. QLC+ must send feedback to this server (the universe's *Inputs* feedback IP) and needs a custom `.qxi` profile so paths survive a restart `[QLC §3]`. When it is on, capabilities gain SUBSCRIBE and events are `confirmed`. Reliability in practice is **UNVERIFIED**. The listener accepts datagrams **only from the configured QLC+ host IP**; anything else is dropped and counted. |
| Health | UNKNOWN; there is nothing to probe. It becomes ONLINE when feedback has arrived recently. Optional `health_from = "<device id>"` (the seed sets `qlc_ws`) borrows a sibling device's health, but caps it at **DEGRADED**: when QLC+'s web API is down the lights chip says "no feedback" and commands are still sent, because the OSC path may still work (the web server may stop answering on its own: **UNVERIFIED**, no public source; the §17 soak checks it). A DISABLED sibling (OSC-only mode) also gives DEGRADED "no feedback", and a device with neither `health_from` nor `feedback_port` is DEGRADED "send only" once its socket is open, never UNKNOWN ("Connecting") forever. The group chip counts feedback-only members (devices that send no command, or that a member borrows health from) at most DEGRADED, so the chip follows the command path (`web.components.controls.feedback_only_devices`, mirrored in `panel.js` through `data-capped`). |
| Paths | Any `/[a-z0-9/_-]+`. The seed uses the `/show/look/<slug>` convention, but that prefix lives in **seed data**, not in code. |
| Admin helper | For each OSC path, show the QLC+ input channel (the CRC-16/X-25 hash **+1**, as the QLC+ UI displays it) so an integrator can bind VC widgets without auto-detect `[QLC §3]`. The seed's look paths hash to 11358 / 52146 / 21000 / 30635 (raw), computed with the QLC+ algorithm `[SPIKE]`. |
| Capabilities | RECALL, LEVEL (+ SUBSCRIBE, HEALTH with feedback) |

#### `qlcplus.ws`

Productionize `docs/research/qlcplus-proto/qlcplus_client.py`, which passes 7 tests against the mock, also on 3.13 `[QLC §7]` `[SPIKE]`.

| Aspect | Design |
|---|---|
| Connection | `websockets.asyncio.client.connect(url, additional_headers=Basic, ping_interval=None, compression=None, open_timeout=5, proxy=None)`. The prototype lacks `proxy=None`; add it `[QLC §5.2]`. Use a hand-written reconnect loop with full-jitter backoff from 0.5 to 30 s, and keep retrying on 401. Report 401 as Health ERROR "bad credentials" `[QLC §5.2]`. |
| Requests | One outstanding `QLC+API` request under a lock, matched by command name, with a 3 s timeout. On timeout, close and resync `[QLC §5.2]`. Integers only: `toInt()` turns `1.0` into 0 `[QLC §2.6]`. |
| Heartbeat | `getFunctionsNumber` every 5 s. A count change, or every 12th beat, refreshes the catalog `[QLC §5.2]`. |
| Resync | Function and widget lists → re-resolve names → `getFunctionStatus` for each watched function → re-assert the GM `[QLC §5.2]` |
| Addresses | `function:<name>` or `function#<id>` (RECALL, READ); `stop-group` (RECALL: stop every running function in the group, for an "Off" with no blackout scene); `gm` (LEVEL, 0..1 → `round(v·255)` clamped `[QLC §5.1]`); `widget:<caption>` (LEVEL on a VC slider, polled at 1 Hz `[QLC §2.7]`) |
| Recall semantics | Start the target, then stop the group's other running members. Starting first lets fades cross `[QLC §5.1]`. A member that cannot be resolved (bad address, missing, renamed or duplicate name, unreadable list) is never skipped quietly: the target and every other stop still go out, the member becomes a binding error (also when only a command binding uses it; cleared when a catalog refresh resolves it) and the recall raises `RecallIncomplete`. If the socket drops after the start but before every stop, the recall raises `RecallIncomplete` too, and the stops still owed are remembered with their target and the function list of that time. After the next connect's function list (before its status reads) the target's status is read first: the owed stops go out only if the target still runs; otherwise someone moved on and they are dropped (logged). They are also dropped after a project reload (another function list), for addresses no longer bound (the service's `command_points` after a reload), and one by one when a newer recall's target or group covers the address. Command-only look addresses (from `command_points`, not only watched ones) are resolved at every function-list load, so a look whose function is missing, renamed or duplicated is a binding error ("Needs setup") before the show rather than mid-recall. Starting a running function is a no-op, so the driver sets `idempotent_recall`. |
| Feedback | `FUNCTION\|id\|Running/Stopped` pushes always arrive, from any source `[QLC §2.7]`. Only watched functions are mapped; chaser children are ignored `[QLC §2.10]`. Never fetch `GET /`: polling avoids duplicate-push wiring `[QLC §2.7]`. The GM is write-only on 4.x, so it is server-owned and assumed. |
| Name problems | Duplicate names, missing names and `\|` in names become binding errors shown in admin. The driver never guesses `[QLC §2.10]`. |
| Capabilities | RECALL, LEVEL, READ, SUBSCRIBE, HEALTH, DISCOVER |

**QLC+ host requirements.** Run QLC+ 4.14.4. Start it with `-p`/`-k` (Operate mode) for VC widgets and `--web-auth` with a **level-20** `automation` account; write all five password-file fields. Firewall 9999 and 7700 to this server and the admin workstation `[QLC §2.3, §5.3]`. On QLC+ 5, use long options only `[QLC §2.1]`.

### 5.5 Simulation, at two levels

1. **The `sim` driver** is in-process and has every capability. It takes `latency_ms`, `drop_rate` and `start_offline`, and exposes `inject_external(address, value)` to simulate someone at the desk. It drives the demo instance and UI work without hardware. The admin "Simulate" card can switch it offline, inject changes and add latency.
2. **Protocol simulators** in `simulators/` exercise the *real* drivers. They also run standalone with `automation-server simulate x32 --port 10023` and the like:
   - `x32.py`, from `mock_x32.py`: no echo to the sender, four `/xremote` slots, a TTL, packet loss `[X32 §10.1]`.
   - `qlcplus_ws.py`, from `mock_qlcplus.py`: 4.14.4 formats, restart and renumber, hang, 401, a 4.13 flavor `[QLC §7]`.
   - `qlcplus_osc.py`, new: records pulses, models Toggle buttons in a Solo Frame per path, and can send feedback.

Maillot's GPL emulator is only for manual testing in a separate process. Do not vendor it `[X32 §10.2]`.

### 5.6 Show-controller slot (future)

- `drivers/conductor.py` holds only a docstring. The `show.conductor` kind stays **unregistered** until a show controller offers a LAN control API that this server can drive: list its looks and allowlisted addresses, fire a look by name, set a level, stream state changes, and accept a scoped, revocable token.
- The swap is a **binding edit only**. Control IDs, panels and templates do not change. Because the seed's QLC+ paths follow `/show/look/<slug>`, such a controller can fire the same VC buttons.
- **Reserved hook:** a future `interlock` setting names a device whose "show running" state makes panels read-only. Not in v1.

---

## 6. Control model

### 6.1 Entities

| Entity | Key fields | Notes |
|---|---|---|
| **Site / brand** | from `config.toml` `[brand]` | One instance = one org (§10) |
| **Device** | `id` (slug), `name`, `driver` kind, `enabled`, `group`, `config` JSON, `secret` ref | Connection details. Only drivers read them. `group` (e.g. Lights, Sound) gives the kiosk header one status chip per group (§11.2); no group, no chip. |
| **Control** | `id` (stable dotted id, e.g. `gym.volume`), `kind`, `label`, `icon`, `params` | What panels refer to. It never names an IP, path or device kind. |
| **Option** | `key`, `label`, `icon`, `confirm` (`none` / `hold`) | One choice in a `scene_group` |
| **Binding** | `device`, `address`, `role`, `min`, `max`, `params` | Belongs to a control (level/mute) or an option (scene_group). Several bindings fan out. |
| **Panel** | `slug` (URL `/panel/<slug>`), `name`, `theme` (dark by default), `auth_mode`, optional PIN override, `settings` | One per wall location. Several kiosks may share a slug; each has its own credential and its own elevation (§9.5). |
| **Placement** | `panel`, `control`, `section` (`main` / `advanced`), `position`, `max_level`, `mute` (paired mute control), `label_override`, `options` (scene groups: the option keys shown; `null` = all) | The advanced page = the same panel's `advanced` section behind the PIN. `options` is the **look filter**: e.g. 4 everyday looks on `main`, all 12 on `advanced` (the control placed in both sections, the advanced placement without a filter) |

### 6.2 Control kinds and values

| Kind | UI | Ops | Value | Needs capability |
|---|---|---|---|---|
| `scene_group` | Tile grid; one active | `select <key>`; `force_select <key>` (advanced and admin only, §7.3) | option key or `null` (none / custom) | RECALL |
| `level` | Vertical fader with a readout | `set <0..1>` | float 0..1 | LEVEL |
| `mute` | Mute button, usually paired under a fader | `set <bool>`, `toggle` | `true` = muted | MUTE |

Panel and admin UIs always send absolute values: a mute tap sends `set` with the opposite of the displayed state. `toggle` stays for API callers only, because two panels toggling at the same moment would cancel out, while two `set true` commands are idempotent `[SEC §3.7]`.

Control `params`:

- `display`: `percent` or `x32_db`. The client renders readouts with the same law the server uses: four linear pieces, 0.75 ≈ 0 dB `[X32 §6.3]`.
- `step`: keyboard and nudge step.
- `hard_max`: an absolute cap for everyone, admin included. Default 1.0.
- `settle_s` (scene groups; default 3.0 s, 0–60): about the longest fade-out between looks. Looks that still report running side by side within it after a look change are treated as a crossfade, not an error (§7.2, §7.3); 0 reports a mix at once. Set in the control editor ("Settle time") or as `settle_s = 6` on the control in the seed.
- `reassert_on`: a list of device ids. When one of them comes back ONLINE, re-send the last commanded value through the command bindings. The seed uses it for the QLC+ Grand Master, which resets to 255 on project load `[QLC §2.8]`. The last commanded value of a `reassert_on` control is **persisted** in `control_memory` (§8.4), written at most every 2 s, so it survives a server restart: the first ONLINE after startup re-sends it. Without this, a server restart followed by a QLC+ restart would leave the GM at 255 with nothing to re-assert. If `qlc_ws` is disabled (open decision 1, option a), nothing triggers the re-assert; the admin "Re-send" covers that case.

### 6.3 Bindings: roles and value mapping

- **`role = "both"`** (default): commands go here and state is read from here.
- **`role = "command"`**: send only. Example: QLC+ OSC pulses.
- **`role = "feedback"`**: listen only. Example: QLC+ WS `function:Gym Full` reports what is really running.
- **Level mapping:** `device = min + level·(max − min)`. The inverse is used for feedback. Use min/max to *calibrate* a binding. Use **placement `max_level`** and control `hard_max` to *cap* it. Leave X32 bindings at the identity (0..1), so `level == fader float` and the dB readout is exact.
- **Primary feedback:** for state, the first `both`/`feedback` binding of a control (or option) is authoritative. Other bindings are command fan-out.

### 6.4 Validation (startup, `check`, admin save)

- **Data integrity.** Every binding's device exists and is enabled. The driver's capabilities include what the kind needs. `check_address(address, kind)` passes. Each scene_group option has at least one command binding. Each placement refers to an existing control. A `mute` pairing points to a `mute` control. `max_level` is in 0..1.
- **Look filters** (a placement's `options`) are checked as *warnings* for that panel (`placement_options`, carrying only the panel slug), never as errors: a filter on a control that is not a scene group is ignored and unknown option keys are ignored (a filter where some keys are stale keeps working with the rest). A filter left with **no** existing key **fails closed**: that placement shows no look and grants none — its section shows "Needs setup" for that control (only there; the control is not broken), and `select`/`force_select`/Re-send through it are refused — because a stale or broken filter must never reveal looks it was meant to hide. A stale filter must not mark the control broken on every panel or block a seed import either. Duplicate keys are dropped when the placement is read. The layout editor refuses an empty choice (tick every look for "all"), ticks no box for a fail-closed row and asks for a choice before the layout can be saved. The seed parser accepts `options = []` as an explicit fail-closed filter (the same `placement_options` warning, no look, "Needs setup"): that is how `seed export` writes a filter stored broken, so a backup always restores; omit the key for "all".
- **Runtime binding errors.** Unresolvable QLC+ function names surface from the driver after it connects, and from a recall for a command-only group member it could not resolve (§5.4).
- **Clean look changes** (warnings; the look works, but choosing another one may leave it running): `shared_look_address` — one device address is a look of two scene groups (exclusivity is per control); `looks_span_devices` — a scene group's looks go to several devices and not every look is on each (a recall stops only the looks on its own device); `look_group_ignored` — once per scene group whose command driver ignores the look group, the driver's `recall_group_note` (QLC+ OSC: every look, hidden ones included, must be a Toggle button in one Solo Frame). **Limits of these checks** (both are left to the hardware acceptance runbook on site): `shared_look_address` compares the raw address strings, so the same QLC+ function written two ways (`function:Name` in one group, `function#<id>` in the other) is not detected; and whether one look is *part of* another (a scene inside a Collection or Chaser look, which the stop would cut out of the new look) cannot be known from the configuration at all, so it is not checked.
- **Failure behaviour.** A failing control is marked `broken` with a reason, rendered disabled ("Needs setup"), and listed on the admin dashboard. Nothing crashes.

### 6.5 Authorization and caps for commands

`ControlService.command(actor, control_id, op, value)` resolves the **actor**:

| Actor | Allowed controls | Effective cap for `level.set` |
|---|---|---|
| Panel, not elevated | Placements in its `main` section | `min(placement.max_level, hard_max)` |
| Panel, elevated (this browser holds a live `as_elev` for this panel, §9.5) | Placements in `main` and `advanced`; the advanced placement wins | `min(advanced placement max_level, hard_max)` |
| User with `controls.operate` (admin dashboard, API) | Any control | `hard_max` |

Over-cap values are **clamped server-side**, not rejected. The ack carries the applied value, so the fader snaps to the cap `[SEC §3.8]`.

**Look filter.** For a scene group, the placement the actor operates (the same one the cap comes from: advanced when elevated, else main) also limits the looks: a panel actor's `select` or `force_select` of a key outside that placement's `options` is refused (`forbidden`, "Not available here"), and so is a Re-send while the shown look is outside it. The check runs again under the control's lock, like every other grant. Users and API callers with `controls.operate` and the system reach every look. Hidden looks never reach that page — neither label nor key, in the HTML, the panel-model JSON, socket snapshots and `state` pushes, acks or toasts: tiles and the panel model list only the shown options, and every state a panel viewer gets is its placement's **view** (`core.looks.panel_view`): a live look the placement hides is sent as `value: null, other: true` (the "another look" sentinel, §7.6), and a mixed-look message names only shown looks, with a generic word for the rest ("Previous look still running", "Several looks running: Full, another look", "Look applied, but another look could not be stopped"). The service keeps those messages structured (a `LookNote`: the issue plus option keys, next to the full text in `error`); admin surfaces, the API and the audit row keep the full text, and ack warnings are worded for the actor's placement. Server logic (no-op, re-apply, cap) always uses the real stored value. When the active look is hidden, the tiles show "Another look is active" and none is lit, and tapping any shown look replaces it. The control's own options are **never** filtered: the exclusivity group sent with a recall (§7.3) is built from every option, so a look chosen on the main page also stops one only the advanced page shows. **Do not split one set of looks across two scene groups** (a small control on `main`, a big one on `advanced`, sharing functions): exclusivity, the no-op check, the command lock and the shown state are all per control, so the small control would stop only its own siblings and both could show a look as active. Use one control with a look filter on its main placement.

### 6.6 Sample site seed (editable data, not code)

`examples/sample-site/seed.toml`, the seed of a fictional site (a gym with QLC+ and an X32). Real sites keep their packs in their own private repositories. **Every host, path, function name, DCA and matrix assignment is a placeholder to confirm on site**, and every address is an RFC 5737 documentation address. The file parses with `tomllib` and all references resolve `[SPIKE]`. It uses `[[controls.options]]` tables because TOML 1.0, which `tomllib` implements, does not allow line breaks inside inline tables.

```toml
# EDITABLE SEED DATA for the sample site's gym. Imported once into an empty DB (or with
# `automation-server seed import --replace`). Afterwards the DB is the source of truth.

[devices.qlc_osc]
name = "QLC+ lighting (OSC commands)"
driver = "qlcplus.osc"
group = "Lights"                # kiosk header status chip; devices sharing a group share one chip
host = "192.0.2.21"             # EDIT ME: lighting PC IP
port = 7700                     # universe 1 = 7700 + (universe - 1)
pulse_hold_s = 0.05
health_from = "qlc_ws"          # borrow the web API's health, capped at DEGRADED (§5.4)

[devices.qlc_ws]
name = "QLC+ lighting (web API read-back)"
driver = "qlcplus.ws"
group = "Lights"
enabled = true                  # set false if QLC+ is not started with --web-auth
url = "ws://192.0.2.21:9999/qlcplusWS"
username = "automation"         # level-20 account in QLC+'s web_passwd
secret = "file:qlc_web_password"  # <data_dir>/secrets/qlc_web_password; never stored in the DB

[devices.x32]
name = "X32 gym console"
driver = "x32.osc"
group = "Sound"
host = "192.0.2.22"             # EDIT ME
port = 10023

[[controls]]
id = "gym.lights"
kind = "scene_group"
label = "Lights"
# settle_s = 3                 # about the longest fade-out between looks (s): a crossfade, not an error

[[controls.options]]
key = "full"
label = "Full"
icon = "sun"
bindings = [
  { device = "qlc_osc", address = "/show/look/gym-full", role = "command" },
  { device = "qlc_ws", address = "function:Gym Full", role = "feedback" },
]

[[controls.options]]
key = "half"
label = "Half Court"
icon = "sun-dim"
bindings = [
  { device = "qlc_osc", address = "/show/look/gym-half", role = "command" },
  { device = "qlc_ws", address = "function:Gym Half", role = "feedback" },
]

[[controls.options]]
key = "game"
label = "Game"
icon = "trophy"
bindings = [
  { device = "qlc_osc", address = "/show/look/gym-game", role = "command" },
  { device = "qlc_ws", address = "function:Gym Game", role = "feedback" },
]

[[controls.options]]
key = "off"
label = "Off"
icon = "power"
confirm = "hold"                # 800 ms hold-to-confirm on the wall panel
bindings = [
  { device = "qlc_osc", address = "/show/look/gym-off", role = "command" },
  { device = "qlc_ws", address = "function:Gym Off", role = "feedback" },
]

[[controls]]
id = "gym.brightness"
kind = "level"
label = "Brightness"
display = "percent"
reassert_on = ["qlc_ws"]        # QLC+ resets the Grand Master to 255 on project load
bindings = [{ device = "qlc_osc", address = "/gym/master", role = "command" }]  # VC GM input binding

[[controls]]
id = "gym.volume"
kind = "level"
label = "Volume"
display = "x32_db"
bindings = [{ device = "x32", address = "/main/st/mix/fader" }]

[[controls]]
id = "gym.mute"
kind = "mute"
label = "Mute"
bindings = [{ device = "x32", address = "/main/st/mix/on" }]   # driver inverts: on=1 means unmuted

[[controls]]
id = "gym.mics"
kind = "level"
label = "Mics"
display = "x32_db"
bindings = [{ device = "x32", address = "/dca/1/fader" }]      # EDIT ME: confirm DCA 1 = mics

[[controls]]
id = "gym.mics.mute"
kind = "mute"
label = "Mics mute"
bindings = [{ device = "x32", address = "/dca/1/on" }]

[[controls]]
id = "gym.music"
kind = "level"
label = "Music"
display = "x32_db"
bindings = [{ device = "x32", address = "/dca/2/fader" }]      # EDIT ME: confirm DCA 2 = playback

[[controls]]
id = "gym.music.mute"
kind = "mute"
label = "Music mute"
bindings = [{ device = "x32", address = "/dca/2/on" }]

[[controls]]
id = "gym.lobby"
kind = "level"
label = "Lobby speakers"
display = "x32_db"
bindings = [{ device = "x32", address = "/mtx/01/mix/fader" }] # EDIT ME: zone feed, if any

[[controls]]
id = "gym.lobby.mute"
kind = "mute"
label = "Lobby mute"
bindings = [{ device = "x32", address = "/mtx/01/mix/on" }]

[[panels]]
slug = "gym"                    # URL: /panel/gym
name = "Gym"
theme = "dark"                  # kiosk theme: dark | light | system (§10.2)
main = [
  { control = "gym.lights" },               # add options = ["key", ...] to show only some looks here
  { control = "gym.volume", mute = "gym.mute", max_level = 0.75 },   # 0.75 -> step 767 = -0.01 dB
]
advanced = [
  { control = "gym.lights" },
  { control = "gym.brightness" },
  { control = "gym.volume", mute = "gym.mute", max_level = 0.875 },  # step 895 = +5.0 dB
  { control = "gym.mics", mute = "gym.mics.mute", max_level = 0.75 },
  { control = "gym.music", mute = "gym.music.mute", max_level = 0.75 },
  { control = "gym.lobby", mute = "gym.lobby.mute", max_level = 0.75 },
]
```

**QLC+ show-file work this seed assumes** (checklist in `docs/runbooks/`):

- **Functions.** Create `Gym Full`, `Gym Half`, `Gym Game` and `Gym Off`, with unique names and no `|`. `Gym Off` is an all-zero scene so its "running" state can be read back. Put fade times on the functions themselves `[QLC §2.10, §5.3]`.
- **VC buttons.** Use Toggle buttons in one Solo Frame, bound to the four OSC paths. Set the GM slider's input binding to `/gym/master`.
- **Operate mode.** Start with `-p` `[QLC §2.8]`.

`examples/demo/seed.toml` mirrors this with `sim` devices and a neutral brand. It is used for demos and the CI smoke test.

---

## 7. State and events

### 7.1 `ControlState`

```python
class Status(enum.StrEnum):
    UNKNOWN = "unknown"      # no information yet (startup, device never answered)
    PENDING = "pending"      # we sent a command; waiting for device confirmation
    CONFIRMED = "confirmed"  # value reported by a device (push, reply, poll, feedback binding)
    ASSUMED = "assumed"      # one-way path: we sent it; nothing can confirm it
    ERROR = "error"          # command failed or was not confirmed in time

@dataclass(slots=True)
class ControlState:
    value: float | bool | str | None
    status: Status
    available: bool          # False when every command device is OFFLINE/ERROR/DISABLED (UNKNOWN does not disable)
    origin: str | None       # connection id / "api" / "device" / "system"
    error: str | None        # full text (admin, API, audit); panels get a per-viewer wording
    note: LookNote | None    # scene groups: the structured form of a mixed-look error (never sent)
    other: bool              # panel views only: a look this placement hides is live (value is None)
    ts: float                # wall clock, for display
    seq: int                 # monotonically increasing per control (clients drop stale messages)
    # property mixed: ERROR because other looks run next to the (running) shown one
```

Live device state is **never persisted**. It is rebuilt from devices on startup `[FH §11]`. The one exception is the last *commanded* value of a `reassert_on` control (§6.2), kept in `control_memory`. After a restart it is shown with status ASSUMED until a device confirms it.

### 7.2 Event flow

```
driver task ──sink(PointEvent|HealthEvent)──► ControlService.queue (asyncio.Queue, unbounded, O(1) put)
                                                     │  run(): one consumer task, all state mutation here
   reverse index (device_id, address) ──► [(control_id, option_key|None, binding)]
                                                     ▼
                                      StateStore.apply(...) ──► Hub.publish(state msg)  (throttled ≤ 20 Hz per control)
                                                                   └─► per-connection send queues ─► sockets
```

- **Reverse index.** Built in `load()` from `both`/`feedback` bindings. Rebuilt on any config change, and each driver's `watch()` set is re-sent.
- **Scene groups.** An option is active while its primary feedback point reports `True`; a newly started option (`False` → `True`) is shown, and re-reports of an option already active (reads, resyncs) never reorder them. When the shown option reports `False`, the newest other active option is shown, or `null` (no tile lights) when none is. **A scene group is CONFIRMED only when the shown option reports active and no other option does.** Otherwise it is ERROR with the shown option as its value and a plain message: "Previous look still running: <labels>" (the shown look is the one the server last commanded), "Several looks running: <labels>" (started elsewhere, e.g. desk presses) or "Look applied, but these could not be stopped: <labels>" (a recall could not stop them and they have not reported stopped since). It heals by itself: when the others report stopped, the group is CONFIRMED again. The same message is the scene group's note on the panels (`[data-look-note]`, worded for the looks that panel's placement shows, §6.5) and the status line on the admin dashboard; on the panels the shown look's tile stays active, with a warning ("Active, another look still on"). **Crossfades settle first.** Looks fade, so two looks reporting running side by side right after a change are normal for a moment: each scene group has a settle window, `settle_s` (default 3 s, 0–60; about the longest fade-out between looks). A mix that feedback alone produced (a desk change, a restart that found two looks running) shows the newest look ASSUMED, without an error, until the window has passed; only a mix that outlives it becomes the ERROR. A select keeps PENDING through it (below). A recall's doubt ("could not be stopped") is never held.
- **Health.** A `HealthEvent` updates `available` for every control bound to that device and is published as a `health` message. An ONLINE transition triggers `reassert_on` (§6.2) and a `read()` of watched feedback points.

### 7.3 Command path: optimistic UI and reconciliation

```
command(actor, control, op, value):
  1. authorize + cap (§6.5)            -> 403 / clamp
  2. control.broken or not available   -> ack {ok:false, error:"Lights offline"}   (never queue)
  3. scene_group select: if state.value == key and state.status in {PENDING, CONFIRMED, ASSUMED}
       (or ERROR while its feedback reports it running, e.g. next to another look): ack {ok:true, noop:true}
       (protects QLC+ Toggle buttons from being toggled off. PENDING is included: two people
       tapping "Full" inside the 2 s confirm window must not send two pulses, because the second pulse
       would toggle the look OFF. `force_select` and the admin Re-send skip this check, except that they
       refuse — ack {ok:true, noop:true, error:"Already active (confirmed by the device)"}, nothing sent —
       when the device reports the key running (CONFIRMED, or that ERROR): re-pulsing a running look
       turns it off. Both UIs disable Re-send while the scene is confirmed.)
       RE-APPLY: when every command driver of the option has `idempotent_recall` (qlcplus.ws, sim),
       none of this applies: the select is sent again (start the look, stop every other one), which
       clears a drifted or mixed stage; force_select / Re-send are not refused either. The per-control
       lock and the socket rate limits still apply. Panels learn it per control (model `reapply`,
       `data-reapply="true"`) and then send a repeat tap instead of only nudging the tile.
  4. send to every command/both binding (gather); DeviceUnavailable -> ack error, state unchanged.
     "Sent but incomplete" counts as sent: a RecallIncomplete with started=True (a look that could
     not be stopped) or a failed binding while another was delivered. The state moves to the new
     value as below, with error = "Look applied, but these could not be stopped: <labels>" /
     "Not sent to <devices>" (a binding whose send timed out: "Not acknowledged by <devices>", as it
     may still land), the ack is {ok:true, error:<that warning>} (panels and the dashboard
     toast it; older clients ignore it) and the audit row carries detail.warning. The looks it could
     not stop stay in doubt (never a clean CONFIRMED) until they report stopped or a later recall
     stops them.
  5. state <- value, status = PENDING if any bound device can confirm (READ|SUBSCRIBE and not OFFLINE)
                       else ASSUMED;   origin = actor.conn_id; seq += 1; publish
  6. arm confirm timer (2.0 s; level controls re-arm on each set)
  7. ack {ok:true, applied:value}; audit (coalesced, §9.8)
reconcile(PointEvent confirmed=True): state <- device value, status CONFIRMED, cancel timer, publish
   (scene groups: a PENDING select settles only when its look reports active and no other look does;
   a Running target next to a still-running previous look keeps it PENDING)
timer expiry: status ERROR "Not confirmed by <device>", read() feedback points, publish (client shows a toast)
   (scene groups whose look reports active: CONFIRMED when it runs alone — a re-apply that changed
   nothing pushes nothing — else, once the group's settle window (`settle_s`, opened by the select)
   has passed, ERROR "Previous look still running: <labels>", which heals to CONFIRMED when they
   stop; before that it stays PENDING and the settle timer decides. "Not confirmed" keeps the 2 s
   window. Fades can outlast both, so this is never a wait in recall(): both are service timers.)
send timeout: a recall still running after send_timeout_s is never cancelled; the command fails
   ("sent, not acknowledged"), the state keeps its value with error "Sent, not acknowledged" and the
   feedback is read back. When the recall finishes, its outcome is applied under the control's lock
   like a deferred event — delivered (or started but incomplete) records the look as if the command
   had just succeeded and writes its audit row (same actor and op, detail.warning "Applied after a
   timeout"); a failure clears the note — unless another command for the control ran since.
toggle hazard: on a path without `idempotent_recall`, a select/force_select of a look the feedback
   reports running that is not the shown one ("Several looks running: B, A", tap A) is not sent —
   a pulse would turn it off: ack {ok:true, noop:true, error:"That look is already on"} (not while a
   select is PENDING: the server just switched away from that look, which is only fading out).
```

- **Others see it at once.** The optimistic state goes to every connected panel, so they reflect the change immediately.
- **Last writer wins.** If the device later reports a different value, for example someone at the desk moving the fader at the same time, the store adopts the device value `[X32 §7.1]`.
- **X32 levels.** Confirmation comes from the driver's delayed GET (§5.3). For QLC+ scene groups in the seed, it comes from WS `FUNCTION` pushes. The OSC-only brightness stays ASSUMED.
- **Not in scope: re-asserting a look after a reconnect.** Scene groups are still never re-sent when a device comes back or QLC+ reloads its project (`reassert_on` is ignored for them, §6.4). Re-asserting the selected look for `idempotent_recall` drivers after a QLC+ reconnect is a possible follow-up (issue #13 part 2, item 3); today an operator re-applies it from the panel.
- **Recovering from wrong assumed state.** If an assumed state is wrong (someone changed lights at the desk with no feedback), the advanced page offers **Re-send** (`force_select`). This is the cost of running OSC with no read-back, and why open decision 1 recommends WS read-back.

### 7.4 Slider throttling: three layers

| Layer | Rule | Source |
|---|---|---|
| Browser (`fader.js`) | Optimistic thumb and readout on `input`. Send at most every 50 ms with a trailing send, plus the final value on `pointerup`/`pointercancel`. While dragging and for 400 ms after release, ignore server updates for that control. | `[SEC §3.8]` |
| Server (`ControlService`) | Latest value wins per control. Publish optimistic state at ≤ 20 Hz. | design |
| Driver | Latest value wins per address, at about 30 Hz with leading and trailing sends. The final value is always sent. | `[X32 §7.3]` (the lab sent 47 packets for 300 moves, with the final value delivered) |

The rates are recommendations; console limits are **UNVERIFIED** `[X32 §13.5]`. Slider feel in a real browser is also **UNVERIFIED** `[FH §15]`. Check it on the Pi in M2.

### 7.5 Hub and backpressure

- Each connection gets an outbound queue (64 messages) and a writer task, so one slow kiosk never stalls the fan-out.
- On overflow, drop queued `state`/`health` messages for that connection, mark it stale, and send a fresh `snapshot`. State messages are absolute and idempotent, so nothing is lost.
- Hub groups: `panel:<slug>` sockets get state only for controls placed on that panel, and `admin` gets everything. Presence (connection id, panel, IP, user agent, build id, connected_at, last_seen) feeds the admin dashboard.
- **Inbound limits.** uvicorn's default `ws_max_size` is 16 MiB (`uvicorn/config.py:207`, 0.54.0), so `serve` passes `ws_max_size=65536`. Every inbound frame is validated by the pydantic models in `live/protocol.py`, and an invalid frame closes the socket with 1008. Each connection gets a token bucket of 40 messages/s (burst 80). Excess `cmd` messages get `ack {ok:false, error:"rate"}` and are not executed. Each client IP may hold at most 8 sockets, so a buggy or hostile client on the LAN cannot exhaust the Pi. HTTP request bodies are capped too, before anything reads them (`web/middleware.BodyLimitMiddleware`: 16 KiB for `/login`, `/setup`, `/pair`, `/panel/*` and `/kiosk`; about 2 MiB for the seed import; 256 KiB elsewhere; no body on `GET`/`HEAD`), and `serve` passes `limit_concurrency=server.limit_concurrency` (default 256).

### 7.6 Live protocol (JSON over WebSocket)

These are pydantic models in `live/protocol.py` and the same schema serves panels and admin. Proven in the spike: command → optimistic broadcast to both sockets → ack → confirmed broadcast `[SPIKE]`.

| Direction | Message | Purpose |
|---|---|---|
| C→S | `{"type":"hello","build":"…","section":"main"\|"advanced"}` | The server replies with a `snapshot` |
| C→S | `{"type":"ping"}` | Heartbeat; the client drops the socket after 10 s without traffic `[SEC §3.5]` |
| C→S | `{"type":"cmd","id":17,"control":"gym.volume","op":"set","value":0.62}` | Ops: `select`, `force_select`, `set`, `toggle` |
| C→S | `{"type":"activity"}` | Sent at most every 15 s while someone touches the advanced page; keeps elevation alive |
| S→C | `{"type":"snapshot","build":"…","now":1792345678901,"state":{…},"health":{…},"elevation":{"active":true,"expires_in":118}}` | Full state after `hello`, reconnect or overflow. `now` (server epoch ms) lets the header clock correct a kiosk with no RTC or NTP (§14.1). |
| S→C | `{"type":"state","control":"…","value":…,"status":"pending","available":true,"origin":"c42","seq":9,"error":null,"other":false,"mixed":false}` | Delta. Panel sockets get scene groups as their placement shows them: a hidden live look is `value:null, other:true` (its key is never sent) and a look message names only shown looks; `mixed` is true for an ERROR whose shown look runs next to another one. Both default to `false` (older clients ignore them) |
| S→C | `{"type":"health","device":"x32","status":"online","detail":""}` | Device chips |
| S→C | `{"type":"ack","id":17,"ok":true,"applied":0.62,"noop":false}` | Per command |
| S→C | `{"type":"elevation","active":false}` | Elevation ended; the client runs `location.replace('/panel/<slug>')` `[SEC §2.2]` |
| S→C | `{"type":"reload"}` | The admin changed this panel's layout |
| S→C | `{"type":"theme","mode":"dark"\|"light"\|"system"}` | The panel's stored theme changed. The client sets `data-theme` and the `color-scheme` meta without a reload. |
| S→C | `{"type":"sleep"}` / `{"type":"wake"}` | Reserved for schedules (v1.1) |
| S→C | `{"type":"error","code":"unpaired"\|"revoked"\|"forbidden"}` then close 4401/4403 | Terminal: the client does not retry and goes to `/kiosk` |

- **`section` is a hint, not a grant.** `hello.section` only selects which placements the snapshot describes. The server decides what a socket may *operate* from its credential and a live elevation (§6.5, §9.5). An advanced-page socket whose snapshot shows `elevation.active == false`, for example after a server restart, runs `location.replace('/panel/<slug>')` at once.
- **Client.** `live.js` is the research `LiveSocket` `[SEC §3.5]`, with one change: close codes 4401 and 4403 are terminal and trigger `location.replace('/kiosk')`.
- **Behaviour kept from the research version.** Backoff of 0.5→10 s with equal jitter; a heartbeat with immediate drop, without waiting for Chromium's 60 s close handshake; **never queuing commands**; a full snapshot on reconnect; reload when the build id changes. `[data-conn]` drives the offline banner and dims controls `[SEC §3.5]`.
- **Server shutdown.** On shutdown the server closes with 1012, and the client reconnects `[SEC §3.5]`.

---

## 8. Persistence

### 8.1 What lives where

| Store | Holds | Edited by | Reload |
|---|---|---|---|
| `config.toml` in the data dir, plus env | server bind, `https`, allowed hosts and origins, brand, session timeouts, argon2 profile, `setup_page`, seed path | integrator, over SSH | restart |
| `secrets/` (0700, files 0600) | `session_key`, `pin_pepper`, `setup_token` (first run only), device secrets such as `qlc_web_password` | CLI, `init` | restart |
| SQLite `app.db` | users, sessions, devices, controls, options, bindings, panels (including each panel's theme), placements, panel tokens, pairing codes, PINs, settings, `control_memory` (last commanded value of `reassert_on` controls), audit log | admin UI and CLI | live |
| In memory only | control state, device health, elevations, throttles, presence | – | rebuilt on start |

Branding stays in `config.toml` for v1 by design; open decision 10 covers editing it in the admin UI later. The admin "Brand" page shows a read-only preview and contrast warnings.

### 8.2 Settings loader

pydantic-settings 2.16 with `TomlConfigSettingsSource`. The spike checked: TOML values load, env beats TOML, and nested env uses `__` (`AUTOMATION_SERVER__PORT=9100`) `[SPIKE]`.

```python
class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AUTOMATION_", env_nested_delimiter="__", extra="forbid")
    data_dir: Path                       # AUTOMATION_DATA_DIR > $STATE_DIRECTORY (systemd) > ./instance
    server: ServerSettings = ServerSettings(); brand: BrandSettings = BrandSettings()
    security: SecuritySettings = SecuritySettings(); seed: SeedSettings = SeedSettings()
    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings):
        toml = TomlConfigSettingsSource(settings_cls, toml_file=resolve_data_dir() / "config.toml")
        return (init_settings, env_settings, toml)            # init > env > config.toml > defaults
```

The default brand is neutral: `product_name = "Control Panel"`, a grey/blue accent, the system font stack. A missing `config.toml` gives the defaults `[SPIKE]`.

### 8.3 Data directory

```
$AUTOMATION_DATA_DIR/               # /var/lib/automation-server under systemd StateDirectory= [SEC §5]
├── config.toml   seed.toml
├── app.db  app.db-wal  app.db-shm
├── backups/  app-<utc>-v<N>.db     # before every migration + nightly (keep 14)
├── brand/    logo.svg  logo-dark.svg  favicon.svg  fonts/*.woff2
└── secrets/  session_key  pin_pepper  [setup_token]  qlc_web_password
```

The dev default is `./instance/`, which `.gitignore` already ignores along with `*.db*` and `.sesskey`.

### 8.4 SQLite schema (v2, `user_version = 2`)

The tables are SQLModel models in `db/tables.py`. Every connection sets `PRAGMA journal_mode=WAL` and `PRAGMA foreign_keys=ON`; a foreign-key violation raised as expected in the spike `[SPIKE]`. Timestamps are UTC ISO-8601 strings and JSON columns hold validated pydantic dumps.

```sql
CREATE TABLE users (
  id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, display_name TEXT,
  role TEXT NOT NULL CHECK (role IN ('admin','operator')), pw_hash TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1, consecutive_failures INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_login_at TEXT, password_changed_at TEXT);
CREATE TABLE sessions (
  sid_hash TEXT PRIMARY KEY,                         -- sha256(sid); the raw sid only lives in the cookie
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, expires_at TEXT NOT NULL, ip TEXT, user_agent TEXT);
CREATE TABLE devices (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, driver TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
  group_label TEXT,                                  -- kiosk status-chip group (seed key `group`)
  config TEXT NOT NULL DEFAULT '{}', secret_ref TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE controls (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('scene_group','level','mute')),
  label TEXT NOT NULL, icon TEXT, params TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE control_options (
  id INTEGER PRIMARY KEY, control_id TEXT NOT NULL REFERENCES controls(id) ON DELETE CASCADE,
  key TEXT NOT NULL, label TEXT NOT NULL, icon TEXT, confirm TEXT NOT NULL DEFAULT 'none',
  position INTEGER NOT NULL DEFAULT 0, UNIQUE (control_id, key));
CREATE TABLE bindings (
  id INTEGER PRIMARY KEY, control_id TEXT NOT NULL REFERENCES controls(id) ON DELETE CASCADE,
  option_id INTEGER REFERENCES control_options(id) ON DELETE CASCADE,       -- NULL for level/mute
  device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE RESTRICT,
  address TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'both' CHECK (role IN ('both','command','feedback')),
  min REAL NOT NULL DEFAULT 0, max REAL NOT NULL DEFAULT 1, params TEXT NOT NULL DEFAULT '{}',
  position INTEGER NOT NULL DEFAULT 0);
CREATE TABLE panels (
  id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
  theme TEXT NOT NULL DEFAULT 'dark' CHECK (theme IN ('dark','light','system')),       -- kiosk theme (§10.2)
  auth_mode TEXT CHECK (auth_mode IN ('pairing','allowlist','open')),         -- NULL = site default
  allowed_cidrs TEXT NOT NULL DEFAULT '[]', settings TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE panel_controls (
  panel_id INTEGER NOT NULL REFERENCES panels(id) ON DELETE CASCADE,
  control_id TEXT NOT NULL REFERENCES controls(id) ON DELETE CASCADE,
  section TEXT NOT NULL CHECK (section IN ('main','advanced')), position INTEGER NOT NULL DEFAULT 0,
  max_level REAL, mute_control_id TEXT REFERENCES controls(id) ON DELETE SET NULL, label_override TEXT,
  options TEXT,                                      -- v2: look filter, JSON option keys; NULL = all
  PRIMARY KEY (panel_id, control_id, section));
CREATE TABLE panel_tokens (                          -- pairing credentials (revocable)
  id TEXT PRIMARY KEY, panel_id INTEGER NOT NULL REFERENCES panels(id) ON DELETE CASCADE,
  secret_hash TEXT NOT NULL, created_at TEXT NOT NULL, last_seen_at TEXT, last_ip TEXT, user_agent TEXT,
  revoked_at TEXT);
CREATE TABLE pairing_codes (
  code_hash TEXT PRIMARY KEY, panel_id INTEGER NOT NULL REFERENCES panels(id) ON DELETE CASCADE,
  created_by INTEGER REFERENCES users(id) ON DELETE SET NULL, expires_at TEXT NOT NULL, used_at TEXT);
CREATE TABLE pins (                                  -- v1: one 'site' row + optional per-panel overrides
  id INTEGER PRIMARY KEY, scope TEXT NOT NULL CHECK (scope IN ('site','panel')),
  panel_id INTEGER REFERENCES panels(id) ON DELETE CASCADE, label TEXT NOT NULL DEFAULT 'default',
  pin_hash TEXT NOT NULL, created_at TEXT NOT NULL, rotated_at TEXT);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL, updated_by INTEGER);
CREATE TABLE control_memory (                        -- last commanded value of reassert_on controls (§6.2)
  control_id TEXT PRIMARY KEY REFERENCES controls(id) ON DELETE CASCADE,
  value TEXT NOT NULL, updated_at TEXT NOT NULL);    -- JSON value; written at most every 2 s
CREATE TABLE audit_log (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL,
  actor_type TEXT NOT NULL CHECK (actor_type IN ('user','panel','api','system','device')),
  actor_id TEXT, action TEXT NOT NULL, target TEXT, detail TEXT NOT NULL DEFAULT '{}', ip TEXT);
CREATE INDEX audit_ts ON audit_log(ts);
CREATE TABLE api_tokens (                            -- reserved for v1.1; created now so no migration is needed
  id TEXT PRIMARY KEY, label TEXT NOT NULL, secret_hash TEXT NOT NULL, scopes TEXT NOT NULL DEFAULT '[]',
  created_by INTEGER REFERENCES users(id) ON DELETE SET NULL, created_at TEXT NOT NULL, last_used_at TEXT,
  revoked_at TEXT);
```

`settings` keys and defaults:

| Key | Default |
|---|---|
| `panel.auth_mode` | `pairing` |
| `panel.dim_after_s` | 120 |
| `panel.idle_return_s` | 300 |
| `elevation.idle_s` | 120 |
| `elevation.absolute_s` | 900 |
| `pin.length` | 6 |
| `pin.free_attempts` | 4 |
| `audit.retention_days` | 180 |

Sources: `[SEC §2.1–2.3, §3.4]`.

### 8.5 Migrations, seed, backups

- **Migrations.** `db/migrations.py` holds `MIGRATIONS: list[tuple[int, Callable[[Connection], None]]]`.
  - On startup: read `PRAGMA user_version`. If it is 0, call `SQLModel.metadata.create_all()` and set it to the current version.
  - v2: `ALTER TABLE panel_controls ADD COLUMN options TEXT` (a placement's look filter, §6.1). It stores option **keys**, not `control_options.id`, because option rows are re-inserted on every control save. A malformed stored value (or an empty list) is logged and read as `()` — fail closed: the placement shows no look until its looks are picked again (§6.4); it never stops `load_site`.
  - Otherwise, take a `sqlite3` online backup into `backups/` and apply pending steps in one transaction.
  - **Refuse to start** if the DB version is newer than the code. Alembic is deferred until the schema churns `[FH §11]`.
- **Seed.** `automation-server seed import [--replace] FILE` validates the whole file with the same pydantic models and the validator (§6.4) before writing. `seed export` writes the DB back to TOML with `tomli-w` (round trip checked `[SPIKE]`), so the gym configuration can live in git as a backup.
- **Backups.** A nightly housekeeping task makes a DB backup, prunes the audit log, and deletes expired sessions and pairing codes. Admin → System → "Download backup" streams a fresh `sqlite3` backup (admin only, audited).
- **DB calls stay off the event loop.** Use sync SQLModel in FastAPI `def` routes or FastHTML sync handlers, both of which run in a threadpool `[FH §11]` (`core.py:330-331`). Async code uses `await anyio.to_thread.run_sync(...)`. The control hot path never touches the DB, and audit writes go through a queue (§9.8).

---

## 9. Auth and security

### 9.1 Admin login

- **Hashing.** `pwdlib.PasswordHash` with Argon2id. `security.argon2_profile = "auto"` uses the OWASP-minimum profile (m = 19 MiB, t = 2, p = 1) on ARM or under 4 GB RAM, otherwise `PasswordHash.recommended()`. `verify_and_update()` re-hashes when the profile changes; the spike observed the upgrade from a 19 MiB to a 64 MiB hash on 3.13 `[SEC §1.1]` `[SPIKE]`.
- **Hash off the event loop.** Verify with `anyio.to_thread.run_sync(..., limiter=CapacityLimiter(2))` `[SEC §1.1]`.
- **No user enumeration.** Unknown usernames are verified against a `DUMMY_HASH` and get the same generic error `[SEC §1.1]`.
- **Password policy** follows NIST 800-63B-4: at least 15 characters, up to at least 64, no composition rules, a bundled top-3000 blocklist, no rotation, no trimming of passwords `[SEC §1.1]`.
- **Throttle.** Backoff keyed by `u:<username>` and `ip:<addr>`: 4 free failures, then 1 s × 2ⁿ capped at 15 min, answered with `429` + `Retry-After` `[SEC §1.4]`.
- **Remembered devices.** A successful sign-in sets `as_device` (`__Host-as_device` with HTTPS; HttpOnly, SameSite=Strict, 400 days, re-issued on every sign-in): a random device id plus, per account, an HMAC tag over the device id, user id, username and `password_changed_at`, keyed from `secrets/session_key` (`auth.devices`). It is not a credential. An attempt from a browser holding a valid tag for that account is throttled on `u:<username>@device:<id>` instead of the shared `u:<username>`, so an attacker elsewhere cannot lock the real user out (NIST 800-63B lets verifiers treat previously used devices apart). It is stateless, so it survives restarts and DHCP changes; a password change or re-created account invalidates the account's tags. A browser that never signed in still shares `u:<username>`.
- **Hard disable.** `users.consecutive_failures` disables the account at 100, as NIST requires the disable step, not only backoff. `automation-server user unlock` (or Admin → Users) re-enables it `[SEC §1.4]`. Failures from remembered devices count too (a copied cookie must not buy unlimited guesses); any successful sign-in resets the count, so a user who signs in from a remembered device undoes an attacker's progress, which needs about a day of guessing at the 15 min cap. `security.hard_disable_after` is fixed at 100: a lower cap would let anyone on the LAN disable an account within minutes through the shared key.
- **Login handler.** Follows the tested handler in `[SEC §1.4]`: it reads the form explicitly, clears and rotates the session, and returns `Redirect("/admin")`.

### 9.2 Sessions

- **Cookie.** The cookie `as_session` (`__Host-as_session` when `server.https = true`) holds only `{"sid": token_urlsafe(32)}`. The Starlette cookie is signed, not encrypted `[FH §14.13]` `[SEC §1.2]`.
- **Server-side row.** The `sessions` table stores `sha256(sid)`. Idle timeout is 30 min and absolute timeout 12 h. `last_seen_at` is written at most once a minute. Logout, password change and user disable delete the rows, and admins can list and kill sessions `[SEC §1.2]`.
- **Cookie flags.** `max_age` equals the absolute timeout, overriding FastHTML's 365-day default. `same_site="lax"`, HttpOnly (always set), and `Secure` only with HTTPS `[SEC §1.2]`.
- **Session key.** `secret_key` comes from `secrets/session_key`, never from `.sesskey` in the working directory `[FH §1.1]`.

### 9.3 First-run bootstrap

- **No default account** (ASVS 6.3.2).
- **Primary path:** `automation-server user create <name> --role admin` prompts with `getpass`, applies the policy, and writes the secrets on first run.
- **Optional path:** while there are zero users and `security.setup_page = true`, the server writes `secrets/setup_token` and logs the `/setup` URL. `/setup` requires the token in a POST field. Once used, the token is deleted and the route answers 404 `[SEC §1.5]`.

### 9.4 Roles and permissions

| Permission | admin | operator | Paired panel | Panel + PIN |
|---|---|---|---|---|
| `panel.use`: main-section controls of *this* panel | ✓ | ✓ | ✓ | ✓ |
| `panel.advanced`: advanced section of *this* panel | ✓ | ✓ | – | ✓ (while elevated) |
| `status.view`: dashboard, health, audit | ✓ | ✓ | – | – |
| `controls.operate`: any control from the dashboard or API | ✓ | ✓ | – | – |
| `config.edit`: devices, controls, panels, settings | ✓ | – | – | – |
| `users.manage`, `security.manage`: users, sessions, PINs, pairing | ✓ | – | – | – |

Routes check **permissions**, not role names, through a `require(perm)` per-route `before=` or a FastAPI dependency `[SEC §1.6]`. Panels are devices, not users.

### 9.5 PIN elevation (advanced page)

- **Storage.** `pin_hash = argon2id(HMAC-SHA256(pin_pepper, pin))`, with the pepper in `secrets/`, so a leaked DB alone cannot be brute-forced offline. 6 digits by default, 4–8 allowed `[SEC §2.1]`. One site-wide PIN, optionally overridden per panel (open decision 8). The peppered verify was exercised on 3.13 `[SPIKE]`.
- **Entry.** The PIN sheet POSTs `pin` via `fetch` to `/panel/{slug}/pin`, and the handler reads `await req.form()` `[SEC §2.4]`.
- **Throttle.** Keyed `pin:<panel_id>:<holder>`, where the holder is the panel token id (`pairing`) or the client IP (`allowlist`, `open`). 4 free attempts, then 30 s doubling to a 15 min cap, never permanent, `429` with the seconds remaining `[SEC §2.3]`. A **site-wide** failure counter backs it up, because the PIN is shared by every panel and an `open`-mode attacker can rotate holders. It raises a dashboard alert at 10 failures in an hour, and above 30 in an hour it adds a 30 s floor to every holder's next attempt. Every attempt is audited.
- **Elevation state.** Held in memory, keyed by `sha256(elev_id)`. A successful PIN creates a random `elev_id` and sets it as cookie `as_elev` (HttpOnly, SameSite=Strict, `Path=/`, no `Max-Age`, so it is a browser-session cookie; `__Host-` prefix and `Secure` with HTTPS). The entry records `{panel_id, holder, iat, last}`. An advanced HTTP request or WebSocket command is elevated only when the cookie's entry exists, is unexpired, names this panel, **and** its holder matches the request's current credential.
  - **Why not key by panel id, as the research sketch does `[SEC §2.2]`:** a slug-keyed elevation would elevate *every* browser on that slug. That means a second kiosk on the same wall, or, in `open` mode, anyone on the Wi-Fi who opens `/panel/gym/advanced` while the wall panel is elevated.
  - Timeouts are 2 min idle and 15 min absolute. Every advanced command and every `activity` message touches the entry. A 1 s sweeper pushes `elevation` `{active:false}` to the sockets that carried that `elev_id`. **Exit** POSTs `/panel/{slug}/lock`, which deletes the entry and expires the cookie. A server restart drops all elevations, which is acceptable `[SEC §2.2]`.
- **Users skip the PIN.** A logged-in user with `panel.advanced` (an admin on a laptop) reaches `/panel/{slug}/advanced` without one.

### 9.6 Panel device authorization

The mode is a site setting with a per-panel override.

| Mode | How it works | Use when | Weakness |
|---|---|---|---|
| **`pairing`** (default, recommended) | The admin issues a 6-digit code (10 min, only its hash stored). The kiosk enters it at `/pair`. The server creates a `panel_tokens` row and sets `as_panel=<token_id>.<secret>` (HttpOnly, SameSite=Strict, Path=/, Max-Age=34560000, i.e. the 400-day cap). The cookie is **re-issued on every panel page load**, so its lifetime slides. Revoking it from admin closes that panel's sockets with 4401 `[SEC §2.0]`. | Normal installs | The kiosk needs a persistent Chromium profile (no `--incognito`, and care with Overlay FS) `[SEC §2.0, §8]` |
| `allowlist` | The panel lists IPs/CIDRs (DHCP reservations). The request IP must match, and `/kiosk` maps an IP to its panel. uvicorn runs with `proxy_headers=False` unless a proxy is configured, so `X-Forwarded-For` is ignored. | Kiosks with read-only or ephemeral profiles | IP spoofing on the LAN; depends on DHCP hygiene |
| `open` | No credential for the main page. The advanced page still needs the PIN. The admin dashboard shows a persistent warning. | Demos and bench testing | Anyone on the network can change the volume `[SEC §2.0]` |

Combine any mode with the AV VLAN and a firewall rule so only panel IPs and admin subnets reach the server `[SEC §2.0]`.

- **Pairing brute force.** `POST /pair` is unauthenticated and the code space is 10⁶. It is throttled per IP (4 free, then backoff) **and** globally. After 10 failed attempts from any source while a code is outstanding, every outstanding code is burned and the admin is told to issue a new one. The code is single-use and only its hash is stored.
  - The burn rule lets anyone who reaches `/pair` cancel outstanding codes with ten wrong guesses (a nuisance during setup, not a bypass). `security.pair_cidrs` (config.toml, empty by default) limits `POST /pair` to the kiosks' networks: other addresses get `403` before anything is charged or counted.
- **Cookie names with HTTPS.** With `server.https = true`, the panel cookie becomes `__Host-as_panel` with `Secure`, like the session cookie (§9.2).
- **Behind a reverse proxy** (open decision 9), uvicorn needs `proxy_headers=True` and `forwarded_allow_ips` set to the proxy's address only. Otherwise every request appears to come from the proxy: the `ip:` login throttle then locks out everyone together, and `allowlist` mode cannot tell panels apart. Do not combine `allowlist` mode with a proxy unless that is configured.

### 9.7 Request hardening

- **`TrustedHostMiddleware`** uses `server.allowed_hosts` (hostname, server IPs, `localhost`). It covers HTTP and WebSocket scopes and stops DNS rebinding `[SEC §1.3]`.
- **`OriginCheckMiddleware`** implements Valsorda's / Go 1.25's algorithm, plus an Origin check on WebSocket handshakes (cross-site WebSocket hijacking).
  - On plain-HTTP LANs, `Sec-Fetch-Site` is absent, so the Origin == Host fallback does the work `[SEC §1.3]`.
  - Stricter than the research snippet: a cookie-authenticated mutation with **no** `Origin` must carry `HX-Request` or `Content-Type: application/json`, or it is rejected. This aligns with OWASP `[SEC §1.3]`.
- **No state changes on GET.** All commands are POST or WebSocket `[SEC §1.3]`.
- **`SecurityHeadersMiddleware`** sends:

  ```
  Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; font-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'
  X-Content-Type-Options: nosniff
  Referrer-Policy: no-referrer
  ```

  - Per CSP Level 3, `'self'` matches same-host `ws:` URLs from an `http:` page (§6.7.2.8 step 4.2.2.2, https://w3c.github.io/webappsec-csp/), so `connect-src 'self'` covers the panel socket. Browser behaviour is **UNVERIFIED** until checked in M2 `[SEC §7]`.
  - FT components must not emit `style=` attributes. Panel models go into `<script type="application/json">` data blocks, which are not executed.
  - Dynamic styling in JS (the hold-to-confirm ring, the burn-in shift, fader fill) uses class changes or direct `el.style.<prop> = …` writes. MDN's `style-src` page says properties set directly on `element.style` are not blocked, but `setAttribute('style', …)` and `style.cssText = …` are (https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Security-Policy/style-src). `style.setProperty('--x', …)` for custom properties is expected to behave like a direct write, but MDN does not say so (**UNVERIFIED**; check in M2).
- **Authenticated HTML and JSON** (admin pages, `/api/v1`) also send `Cache-Control: no-store`, so a shared admin laptop's back button or disk cache does not show audit or user data after logout.
- **htmx config** (`<meta name="htmx-config">`): `selfRequestsOnly: true`, `allowEval: false`, `includeIndicatorStyles: false`, `allowScriptTags: false` `[SEC §7]`.
- **Device side.** QLC+ runs with `--web-auth` and a level-20 account, with port 9999 firewalled. Without auth, any LAN host can send `QLC+SYS|REBOOT` `[QLC §2.3]`. The X32 has no auth, so isolating it on the AV VLAN is the control.

### 9.8 Audit log

- **What is recorded:**
  - Logins: `login_ok`, `login_fail`, `logout`, `session_revoked`.
  - User and PIN events: `user_*`, `pin_ok`, `pin_fail`, `pin_lockout`, `pin_changed`.
  - Elevation and panels: `elevation_start`, `elevation_end`, `panel_paired`, `panel_revoked`, `pair_fail`, `pairing_code_issued`, `pairing_code_cancelled`, `pairing_codes_burned` (the automatic burn after too many wrong codes).
  - Configuration: `device_changed`, `device_simulated`, `config_changed`, `seed_imported`, `setup_completed`, `validation_run`, `backup_downloaded`.
  - Devices: `device_health` (actor type `device`): every status change of a device after its first contact (online → offline, offline → online…), also logged to the journal as `device <id>: <old> -> <new> (<detail>)`.
  - Control commands: `control_command`.
  - The CLI writes the same codes as the web for what it changes (`user_*`, `pin_changed`, `pairing_code_issued`, `seed_imported`), with actor type `system` and actor `cli:<login>`.
- **One registry.** `automation_server.audit.ACTIONS` maps every code to its filter group, tone and words; Admin → Audit and the dashboard read it, and a guardrail test fails on an unregistered code. Targets are spelled one way: `panel:<slug>`, `device:<id>`, a username, a control id.
- **Coalescing.** Fader drags become one row per control after 2 s with no change ("gym.volume 0.62 → 0.40 by panel gym").
- **Typed usernames.** A `login_fail` row names the account only when it exists. For any other name its actor is `unknown user #<8 hex>` (a keyed hash, so repeats correlate): what was typed may be a password, and operators can read and export the audit log.
- **Non-blocking writes.** `AuditLog.record()` is `put_nowait` into a queue, and a writer task batch-inserts every second through a thread.

---

## 10. Theming and white-label

### 10.1 Tokens

`static/css/tokens.css` follows `[SEC §4.1]`:

- `:root { color-scheme: light dark; … }` with semantic tokens written as `light-dark(light, dark)`: `--bg`, `--surface`, `--surface-2`, `--border`, `--text`, `--text-muted`, `--accent`, `--accent-soft`, `--accent-contrast`, `--ok`, `--warn`, `--danger`.
- Sizing tokens: `--radius: 18px`, `--tap-min: 56px`, `--gap: 12px`.
- Brand inputs: `--brand-accent`, `--brand-accent-dark`, `--brand-font`.
- `:root[data-theme=light] { color-scheme: light }` and `:root[data-theme=dark] { color-scheme: dark }`.

Kiosk Chromium 155 and evergreen admin browsers support `light-dark()` and `color-mix()` `[SEC §3.1, §4.1]`. Safari only has `light-dark()` from 17.5, so each stylesheet that uses it ends with a generated `@supports not (color: light-dark(#000, #fff))` block that repeats every such declaration with plain values for each theme (`web/legacy_css.py`; a test fails while a block is stale). Supported kiosk browsers are listed in `docs/runbooks/kiosk-setup.md` → *Supported browsers*.

### 10.2 Theme resolution (server-rendered, no flash, no blocking script)

| Surface | Paths | Default | Stored in | Toggle |
|---|---|---|---|---|
| **Kiosk** | `/panel/{slug}` and `/panel/{slug}/advanced` | the panel's `theme`: **dark** in the seed and for every new panel | `panels.theme` in the DB (server-side, per panel) | Three-way Light / System / Dark on the **advanced page** (POST `/panel/{slug}/theme`, audited, pushed to that panel's other sockets) and in Admin → Panels. The public main page has none. |
| **App** | everything else: `/`, `/login`, `/setup`, `/pair`, `/kiosk`, `/admin/…` | **system** | cookie `as_theme_app` | Three-way segmented control in the header (Light / System / Dark) `[SEC §4.4]` |

- **Why the kiosk theme is stored server-side, not in a cookie as in `[SEC §4.3]`:**
  - With a cookie, the admin's per-panel default would silently stop working on any kiosk that already had a cookie; a year-long cookie always beats the default.
  - A kiosk with a read-only or Overlay-FS profile (`allowlist` mode, open decision 4) would lose a cookie theme at every reboot.
  - An admin laptop opening `/panel/gym` still sees the panel's own theme, never the admin's preference.
- **`/pair` and `/kiosk`** are "other pages", so they follow the system theme as the requirement says. On the Pi, what Chromium reports for `prefers-color-scheme` depends on the desktop setting (**UNVERIFIED**; see §17). It only affects the one-time pairing screen.
- **Beforeware.** `theme_before(req, htmlkw, hdrs)` takes the mode from `panels.theme` on kiosk paths and from the `as_theme_app` cookie elsewhere, and rejects unknown values. It writes `data-theme` and `data-theme-key` onto `<html>` through the per-request `htmlkw` copy (`core.py:760`). It inserts `<meta name="color-scheme" content="dark|light|light dark">` first in `<head>`.
- **No leakage.** An admin's preference never reaches a panel page in the same browser, because kiosk paths ignore the app cookie. The research verified the equivalent property for cookies `[SEC §4.2]`, and the spike re-checked it on 3.13 `[SPIKE]`.
- **No-flash.** The HTML arrives with the right `data-theme`, the `color-scheme` meta lets the browser paint the right background before CSS loads (HTML Standard, cited in `[SEC §4.2]`), and the stylesheet `<link>` is render-blocking in `<head>`. So **no inline pre-paint script is needed**, and CSP stays `script-src 'self'`. In `system` mode, CSS (`color-scheme: light dark`) follows the OS live.
- **Toggling.** `theme.js` (deferred) only handles the toggle: it sets the attribute and the meta and updates `aria-pressed` `[SEC §4.4]`. On app pages it writes the non-HttpOnly `as_theme_app` cookie (SameSite=Lax, 1 year, under the 400-day cap). On the advanced page it POSTs the mode to `/panel/{slug}/theme` instead.
- **Logo swap.** Use two `<img>` elements (`.logo-light`, `.logo-dark`) shown by CSS on `[data-theme]`, plus a `prefers-color-scheme` media rule for `[data-theme=system]`. `<picture media>` would follow the OS instead of a forced theme.

### 10.3 Brand pack

- **Config.** `[brand]` in `config.toml`: `org_name`, `product_name`, `short_name`, `logo`, `logo_dark`, `favicon`, `accent`, `accent_dark`, `font_family`, `font_files`, `support_text` `[SEC §5]`.
- **Generated CSS.** `GET /brand/theme.css` is generated with an ETag and `Cache-Control: no-cache`. Values are **validated, never interpolated raw**: hex matches `^#[0-9a-fA-F]{6}$`, font names come from an allowlist of characters.
- **Contrast.** `--accent-contrast` (black or white text on accent fills) is picked from WCAG contrast. The admin Brand page warns below 4.5:1 `[SEC §5]`.
- **Assets.** `GET /brand/<file>` comes from `data_dir/brand` with content-hash query strings. `manifest.webmanifest` and `<title>` use the brand. Fonts are self-hosted, never Google Fonts at runtime `[SEC §5]`.
- **Neutral default brand.** Inter (bundled), the system accent, and the product name "Control Panel".

### 10.4 White-label guardrails

- `tests/test_white_label.py` fails CI if `src/` (Python, CSS, JS, SVG, HTML) **or `deploy/`** (systemd unit, kiosk launcher, labwc files, Dockerfile: these ship to every org) contains a term from `tests/brand_denylist.txt`. The list holds **SHA-256 digests** of lowercase terms. A digest only stops a term being read by accident: anyone can confirm a guessed term with one hash, and short names and address prefixes are easy to guess. So the public list holds only terms that may be public, and an organisation that must not be named here keeps its own list (plain terms or digests) in its private site repository, whose CI runs this test with `BRAND_DENYLIST_EXTRA` pointing at it. The test splits each file into words (`[a-z0-9]+`, camelCase split), hashes every run of 1 to 4 words and reports `file:line` and the matching words; whole-word matching means `gym` does not trip on "gymnasium". The public list covers the sample site's names, accent and gym wording, and `protosrv` (the research prototypes' codename for cookies, env vars and the entry-point group, `[SEC §4.2, §5]`, which code copied from `docs/research/` would bring along). `examples/` and `docs/` are excluded `[SEC §5]`.
- **Brand-neutral identifiers:** package `automation_server`, CLI `automation-server`, env prefix `AUTOMATION_`, cookie prefix `as_`, systemd unit `automation-server.service`, kiosk script `panel-kiosk`. Open decision 11 covers the product name.
- **New-org onboarding:** `automation-server --data-dir … init --from examples/demo`, then edit `config.toml`, add a logo, and import a seed. No code changes.

---

## 11. UI design language

### 11.1 Principles

These are synthesised from `[SEC §3.6–3.8, §6]`.

- **The common case lives on one screen.** No navigation is needed for normal use, and anything is at most three touches away.
- **Big targets.** Tiles are at least 120×96 px, buttons at least 64 px tall, the fader thumb at least 56×40 px on a track of at least 280 px, keypad keys at least 72 px, with gaps of at least 12 px.
- **State comes from devices.** Every control shows idle, pending, active or confirmed, assumed, and error, never by colour alone.
- **Dark-first kiosk visuals.** A near-black `#0b0d12` background with raised surfaces, never pure black next to the accent, and 16–20 px radii.
- **Motion.** Transitions of 120–180 ms, honouring `prefers-reduced-motion`.
- **Type and colour.** Labels ≥ 18 px, readouts ≥ 24 px, tabular numerals, one accent colour.
- **No hidden gestures.** Home and Exit sit in the same place on every page.

### 11.2 Panel main page (`/panel/gym`, landscape 1280×720/800; adapts from 800×480 up)

```
┌──────────────────────────────────────────────────────────────────────────────────┐
│ [logo] Gym                             (●) Lights  (●) Sound      7:42 PM   [ ⚙ ]│ 64px header
├──────────────────────────────────────────────────────────────────────────────────┤
│  LIGHTS                                                 │  VOLUME                 │
│  ┌───────────────────┐  ┌───────────────────┐           │      -6.0 dB            │
│  │ [sun]             │  │ [sun-dim]         │           │       ┃▓┃               │
│  │ Full     ✓ Active │  │ Half Court        │           │       ┃▓┃  thumb 56x40  │
│  └───────────────────┘  └───────────────────┘           │  0 dB ┼─┼  (cap tick)   │
│  ┌───────────────────┐  ┌───────────────────┐           │       ┃ ┃               │
│  │ [trophy]          │  │ [power]           │           │  ┌───────────────┐      │
│  │ Game              │  │ Off   (hold)      │           │  │ [spk]  Mute   │      │
│  └───────────────────┘  └───────────────────┘           │  └───────────────┘      │
├──────────────────────────────────────────────────────────────────────────────────┤
│ Need help? Text the AV team.                                         (brand text) │
└──────────────────────────────────────────────────────────────────────────────────┘
 overlays: offline banner (bottom) · sleep overlay (hit target, drifting clock) · PIN sheet · toasts
```

The header clock is corrected from the server's `now` in each snapshot (§7.6), because kiosks on an isolated LAN may have no reliable time source (§14.1).

- **Portrait (e.g. 720×1280).** Tiles go in a 2×2 grid on top and a volume card below with a horizontal fader. The layout uses CSS grid with container queries and no JS.
- **Scene tile.** States: idle; pressed (`scale(.97)`, under 100 ms); pending (pulsing outline, 2 s); active (accent fill, check badge, "Active" text); assumed-active (accent fill, hollow badge); error (toast and revert; the scene group's note says why, e.g. "Previous look still running: Full"); unavailable (dimmed, "Lights offline"). Tapping the active tile is a no-op with a gentle nudge animation, except where the look's drivers re-apply it harmlessly (`reapply`, §7.3): then it is sent again. `Off` uses an 800 ms hold-to-confirm ring `[SEC §3.7, §6.2]`.
- **Fader.** A native `<input type=range>` with `writing-mode: vertical-lr; direction: rtl` (Chrome 123+) and `touch-action: none` `[SEC §3.8]`. The readout uses `display` (`x32_db`: −∞ … +10 dB). Ticks mark unity (0 dB) and the cap. On a public panel a tap on the track must not jump the level: `fader.js` accepts only drags that start on the thumb. If the native input cannot be restrained that way (**UNVERIFIED**, §17), use a custom `role="slider"` element. The server-side rise limit proposed in critic review R1 would be the backstop.
- **Mute.** Full fader width, at least 56 px. When muted: solid danger fill, crossed-speaker icon and **MUTED**, and the fader track dims `[SEC §6.4]`.
- **Status chips.** One per device group (Lights, Sound), with text and a dot, never colour alone `[SEC §6.5]`.
- **Gear.** Opens the PIN sheet.
- **Hardening on kiosk pages.**
  - CSS: `overscroll-behavior:none`, `user-select:none`, `touch-action: pan-x pan-y`.
  - JS: `contextmenu`/`dragstart` blocked.
  - Taps are guarded at 600 ms per element.
  - Sleep overlay after `dim_after_s`, return home after `idle_return_s`.
  - A burn-in shift moves static chrome a couple of pixels every few minutes.

  Sources: `[SEC §3.3, §3.4, §3.7, §3.9]`.

### 11.3 PIN sheet and advanced page

- **PIN sheet.** A full-screen sheet with a title, 6 dots (never echoing digits), and a 3×4 keypad (`1–9`, `⌫ 0 ✓`) with keys of at least 72 px. It auto-submits at the configured length. On failure: shake and an `aria-live` "Incorrect PIN". When locked, a countdown. No focused `<input>` (avoids the OS keyboard), and it closes after 30 s idle `[SEC §2.4]`.
- **Advanced page (`/panel/gym/advanced`)**, same header with `Gym · Advanced`:

```
┌──────────────────────────────────────────────────────────────────────────────────┐
│ [logo] Gym · Advanced       (●) Lights (●) Sound   [ Returns in 1:42 ]  [ Exit ] │
├──────────────────────────────────────────────────────────────────────────────────┤
│  [ Lights ]  [ Sound ]  [ Panel ]                     (segmented tabs, 56px)     │
│                                                                                  │
│  Sound:  ┌ Volume ┐ ┌  Mics  ┐ ┌ Music  ┐ ┌ Lobby  ┐                            │
│          │ +1.2dB │ │ -4.0dB │ │ -8.5dB │ │ -12 dB │   channel strips: readout,  │
│          │  ┃▓┃   │ │  ┃▓┃   │ │  ┃▓┃   │ │  ┃▓┃   │   fader, paired mute,       │
│          │ [Mute] │ │ [Mute] │ │ [MUTED]│ │ [Mute] │   label, "assumed" marker   │
│          └────────┘ └────────┘ └────────┘ └────────┘                            │
│  Lights: scene tiles (+ Re-send) · Brightness fader (percent)                    │
│  Panel:  Theme [Light|System|Dark] · device details · Re-sync devices            │
└──────────────────────────────────────────────────────────────────────────────────┘
```

- **Tabs** come from the data: one per device group (`Device.group`, the same labels and order as the header chips) holding the advanced placements whose first command device is in it, then Panel. A control whose devices have no group goes to Sound (channel-strip controls) or Lights. Each control keeps its own form inside a tab (tiles and level cards above, channel strips below).
- **Re-sync devices** (`POST /panel/{slug}/resync`, elevated browser or `panel.advanced`, audited) reads every watched point of the panel's devices again; devices that are down or cannot read are skipped, and each device is re-read at most every 10 s.
- **Exit** sits where the gear sits on the main page. A countdown chip shows the remaining elevation time `[SEC §6.8]`.

### 11.4 Overlays

- **Offline banner.** "Reconnecting to control server…" appears after 1.5 s offline, and controls dim with `pointer-events: none`. Taps never fail silently `[SEC §3.5]`.
- **Unavailable controls.** "server up, X32 offline" shows through the chips and per-control availability, not the banner.

### 11.5 Admin pages (system theme by default; desktop first, responsive)

- **Layout.** A left sidebar (collapsing to a top bar under 900 px) with Dashboard, Panels, Controls, Devices, Users, Security, Audit, Settings, Brand, System. The header carries the product name, theme toggle and user menu.
- **Dashboard.** Live through `/ws/admin`: device health cards (with Simulate on `sim`), connected panels (IP, build, last seen), a live control strip where admins can operate any control, broken bindings, lockout badges, and the recent audit log.
- **Panels.** List; create; edit the main/advanced layout as ordered lists of placements with caps, mute pairing and, for scene groups, the looks shown (one checkbox per option; all ticked stores "all", so looks added later appear; a changed control resets to all); theme; auth mode and CIDRs; "Pair a kiosk" (shows the code and countdown); tokens with Revoke; PIN override.
- **Controls.** Forms for controls, options and bindings, with an address helper per driver (X32 address picker with discovered names; QLC+ function picker from WS discovery; OSC path to QLC+ channel number). Saving runs validation, and "Test" fires the command.
- **Devices.** Create and edit with a driver-specific form generated from `config_model`; secret reference; Apply (restart); health detail; Discover.
- **Users, Security, Audit, Settings, Brand, System:**
  - Users: CRUD, reset password, kill sessions.
  - Security: site PIN set/rotate, elevation timeouts, panel auth mode, active lockouts.
  - Audit: filters.
  - Settings: dimming and idle values.
  - Brand: read-only preview and contrast check.
  - System: version, DB backup download, seed export, validation report.
- **Implementation.** FastHTML components with htmx (`hx-post`, `hx-target`, `hx-swap`, `hx-sync="this:drop"`, `hx-disabled-elt`) and custom toasts. FastHTML's stock toaster has a hard-coded 400 px minimum width `[FH §5]`. Tables use semantic HTML and visible focus styles.

### 11.6 Frontend assets

- No bundler. ES modules under `static/js/`, loaded with `<script type="module">`, and versioned URLs with a content hash (`vurl`-style) for cache busting `[FH §6]`.
- htmx 2.0.11 is vendored for admin pages only. Panel pages need no htmx. Stay on htmx 2.x, because htmx 4 with fasthtml.js is untested `[FH §4, §15]`.
- Icons come from one SVG sprite (`<use href="/static/icons/sprite.svg#sun">`).

---

## 12. Testing strategy

| Layer | What | How |
|---|---|---|
| Unit (`tests/unit/`) | X32 fader law, quantization, float32 step compare, mute polarity; QLC+ reply parsing, `\|` guard, name resolution; OSC channel hash (the seed path vectors and the CRC check value); level mapping and caps; theme resolver; settings precedence; seed validation; permission matrix; throttle math; PIN pepper | Plain pytest with `FakeClock` (no sleeps) |
| Driver contract (`tests/drivers/`) | `x32.osc` against the UDP simulator: GET/SET, no echo → confirm-GET, `/xremote` expiry and renewal, 30 % loss, offline after 6 s, recovery resync, lease-watchdog DEGRADED. `qlcplus.ws` against the WS simulator: catalog, push, exclusive recall, GM re-assert after restart, renumber, hang → reconnect, 401 → ERROR, 4.13 flavor. `qlcplus.osc` against the UDP capture simulator: pulse shape and timing, float values, feedback path. | Simulators as pytest fixtures on ephemeral ports (`serve("127.0.0.1", 0)`), ported from the research tests (23/23 and 7/7 pass on 3.13 `[SPIKE]`) |
| Service (`tests/core/`) | `ControlService` with `sim`: optimistic → confirmed, timeout → error, assumed for one-way paths, idempotent scene select and `force_select`, a second `select` of the same key while PENDING is a no-op (exactly one pulse reaches `qlcplus_osc`), clean look changes (mixed looks are ERROR until the others stop, incomplete recalls warn and keep the looks in doubt, re-apply only where every driver allows it; `tests/core/test_clean_looks.py`), caps per section, elevation required for advanced, `reassert_on` including after a simulated server restart (value from `control_memory`), `health_from` caps at DEGRADED, broken binding degrades rather than crashes, last-writer-wins on external change, two actors writing one level concurrently end on the device's last value | Async tests (`asyncio_mode = "auto"`) |
| Web (`tests/web/`) | Login, generic errors, throttle 401→429, hard disable at 100; session rotation and revocation; CSRF (cross-site `Sec-Fetch-Site` → 403, foreign Origin → 403, no-Origin form POST → 403); TrustedHost 400; setup token flow; pairing → cookie → panel; revoked token → ws 4401; allowlist mode; `open` mode `/kiosk?panel=`; pairing global burn after 10 failures; PIN wrong/right/lockout/expiry; **elevation is per browser** (a second client on the same slug, with or without its own credential, is not elevated after the first enters the PIN); PIN throttle per holder plus site-wide floor; admin socket closed with 4401 within 60 s of session kill or logout; panel theme stored server-side, admin cookie ignored on kiosk paths, `theme` push; `/api/openapi.json` admin-only and no `/api/docs`; `Cache-Control: no-store` on admin pages; brand CSS injection rejected; API JSON 404; ws protocol (hello/snapshot/cmd/ack/broadcast); oversize frame, invalid frame (1008) and rate limit (`ack error:"rate"`) | `fastapi.testclient.TestClient(create_app(test_settings))` **as a context manager** so the lifespan runs `[FH §10.5]`; data dir in `tmp_path`; `sim` devices |
| Robustness | Every driver's `start()` returns at once against an unroutable host (TEST-NET `192.0.2.1`); the OSC decoder survives random and truncated datagrams; the X32 unconnected fallback and the QLC+ feedback listener drop datagrams from foreign source IPs | Plain pytest, plus a small fuzz loop over `drivers/common/osc.py` |
| Guardrails | White-label denylist over `src/` and `deploy/`; no CDN URLs in `src/`; every FastHTML route has an explicit `name=`; no `from fasthtml.common import *` outside `web/` | grep-style tests |
| Smoke | Start `uvicorn` on `examples/demo` and drive `/healthz`, `/kiosk` → `/pair`, and a ws session with the `websockets` client, as the research `check.py` did `[FH §10.5]` | CI job |
| Browser (manual in v1, Playwright in v1.1) | Slider feel, ws reconnect after a server restart and a Wi-Fi drop, `light-dark()` and theme toggle, CSP with real htmx, kiosk flags on the Pi | Checklist in `docs/runbooks/` (these are **UNVERIFIED** in research `[FH §15]` `[SEC §8]`) |
| Hardware acceptance | Section 17 | On site, before go-live |

Pytest configuration (`asyncio_mode = "auto"` under `[tool.pytest.ini_options]` was checked with pytest 9.1.1 and pytest-asyncio 1.4.0 `[SPIKE]`):

```toml
[tool.pytest.ini_options]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "function"
testpaths = ["tests"]
```

---

## 13. Tooling and CI

- **ruff** (`ruff check`, `ruff format`) with `target-version = "py313"`, `line-length = 110`, and rules `E, F, W, I, UP, B, SIM, ASYNC, S, RUF`. Ignore `S101` in tests.
- **pre-commit (optional).** `astral-sh/ruff-pre-commit` at `v0.17.1` (latest tag on 2026-10-18), with hooks `ruff-check --fix` and `ruff-format`, plus `check-toml` and end-of-file fixers.
- **Type checking** is optional in v1. If adopted, run it in CI as non-blocking at first.
- **Local commands:** `uv sync`, `uv run pytest`, `uv run ruff check .`, and `uv run automation-server serve --reload` (one worker; `--reload` stays one process `[FH §10.2]`).

`.github/workflows/ci.yml`:

```yaml
name: ci
on: { push: { branches: [main] }, pull_request: {} }
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7            # v7.0.1 latest on 2026-10-18
      - uses: astral-sh/setup-uv@v10         # v10.3.0; inputs `version`, `enable-cache` exist in its action.yml
        with: { version: "0.9.26", enable-cache: true }   # match the developer's uv
      - run: uv sync --locked                 # fails if uv.lock is stale
      - run: uv run ruff check .
      - run: uv run ruff format --check .
      - run: uv run pytest -q
      - run: uv build && uv run python scripts/check_dist.py wheel dist/*.whl   # every package file
      - run: |                                 # the production install: wheel, no dev group
          UV_PROJECT_ENVIRONMENT=.venv-prod uv sync --locked --no-dev --no-editable
          .venv-prod/bin/python scripts/check_dist.py installed && .venv-prod/bin/python scripts/smoke.py
```

- **Python version.** `uv sync` honours `.python-version` (3.13).
- **Matrix.** Add 3.14 when the dependencies support it.
- **Public repo.** Workflow runs on GitHub-hosted runners do not consume Actions minutes; a private fork's runs do.
- **Ruleset.** Protect `main`: require the `test` check and use PRs.

---

## 14. Deployment

### 14.1 Server (systemd)

- **Install.** Clone to `/opt/automation-server`, then run `UV_PYTHON_INSTALL_DIR=/opt/automation-server/python uv sync --locked --no-dev`. Create a system user `automation`. Run `automation-server --data-dir /var/lib/automation-server init --from examples/<site>`, then `automation-server user create`.
  - **Why `UV_PYTHON_INSTALL_DIR`.** The project needs Python ≥ 3.13. Pi OS Bookworm ships 3.11.2 and Trixie ships 3.13.5 (packages.debian.org, `python3`), so on Bookworm uv downloads a managed interpreter. That interpreter lands in `~/.local/share/uv/python` by default, and the venv's `bin/python` is a symlink into it; a developer checkout's `.venv/bin/python` points at `~/.local/share/uv/python/cpython-3.13.11-…`. If `uv sync` runs as a normal user or as root, that symlink points into `/home` or `/root`. Under the unit's `ProtectHome=yes` both are inaccessible, so the service fails to start. Keeping the interpreter under `/opt` avoids that (`--install-dir` / `UV_PYTHON_INSTALL_DIR`, `uv help python install`, uv 0.9.26).
  - **Network at install time.** `uv sync` needs PyPI, and `git pull` needs GitHub. The repository is public, so cloning and pulling need no credentials; a private fork needs a read-only **deploy key** (or the token form of the one-line installer). Goal 5 assumes the AV LAN has no internet, so install and update over a temporary uplink. Alternatively, build a wheelhouse on a dev machine and copy it across: `uv export --locked --no-dev`, then `pip download --only-binary=:all: --platform manylinux_2_28_aarch64 …` (procedure **UNVERIFIED**). Every locked runtime dependency resolves to binary wheels for `aarch64-unknown-linux-gnu` / Python 3.13 (checked with `uv pip compile --only-binary :all: --python-platform aarch64-unknown-linux-gnu`; see critic review V1), so a Pi needs no compiler.
  - **Time.** Wall-clock time drives session expiry, audit timestamps and the panel header clock. An isolated LAN has no NTP, a Pi 4 has no RTC, and a Pi 5's RTC needs a battery. Run `chrony` on the server, serving the AV VLAN (`local stratum 10` fallback; ideally sync it from the site LAN's NTP), and point the kiosks at it. The panel clock also corrects itself from the server's time in each `snapshot`.
- **Update.** `git pull && UV_PYTHON_INSTALL_DIR=/opt/automation-server/python uv sync --locked --no-dev && systemctl restart automation-server`. Migrations back up the DB automatically (§8.5). Also copy `backups/` off the box regularly (Admin → System → Download backup, or `seed export` into git): a backup on the same SD card dies with the card.

```ini
# deploy/systemd/automation-server.service
[Unit]
Description=Automation Server (control panels)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0                   # never stop retrying; the default (5 starts in 10 s) would give up

[Service]
User=automation
Group=automation
WorkingDirectory=/opt/automation-server
StateDirectory=automation-server          # /var/lib/automation-server, owned by User=, exported as $STATE_DIRECTORY
StateDirectoryMode=0750
ExecStart=/opt/automation-server/.venv/bin/automation-server serve --host 0.0.0.0 --port 8000
Restart=always
RestartSec=2
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
# AmbientCapabilities=CAP_NET_BIND_SERVICE   # only if serving on port 80

[Install]
WantedBy=multi-user.target
```

- **Restart limit.** systemd's defaults are `DefaultStartLimitIntervalSec=10s` and `DefaultStartLimitBurst=5` (`man systemd-system.conf`). With `RestartSec=2`, a crash loop, for example a bad `config.toml`, can hit that limit, and the unit then stays down until someone intervenes. `StartLimitIntervalSec=0` disables the limit (`man systemd.unit`), so the panels recover by themselves once the cause is fixed.
- **`serve`.** Runs `uvicorn.run("automation_server.app:create_app", factory=True, workers=1, proxy_headers=settings.server.proxy_headers, forwarded_allow_ips=settings.server.forwarded_allow_ips, ws_max_size=65536, limit_concurrency=settings.server.limit_concurrency)`, with **one worker, always** `[FH §10.2]`. `ws_max_size` overrides the 16 MiB default (§7.5). Logs go to journald. The import-string form is required for `--reload`: uvicorn exits if reload or workers is used with an app object (`uvicorn/main.py:614-618`, 0.54.0). Leave `ws` at uvicorn's default; `websockets-sansio` is also available (`uvicorn/config.py:58-64`).
- **Data dir.** Resolved from `AUTOMATION_DATA_DIR`, else `$STATE_DIRECTORY` `[SEC §5]`, else `./instance`.
- **Host hardware** is open decision 3.
- **Network.** A DHCP reservation for the server. Kiosks use an IP literal or `control.local` (avahi); both are listed in `allowed_hosts`.

### 14.2 Docker (optional)

- **Image.** Base `python:3.13-slim`, then `COPY --from=ghcr.io/astral-sh/uv:0.9.26 /uv /uvx /bin/`.
- **Two-step sync.** `uv sync --locked --no-install-project --no-dev` with a cache mount, then copy the source and run `uv sync --locked --no-dev`. Set `UV_COMPILE_BYTECODE=1` and `UV_LINK_MODE=copy`. All of these patterns are in uv's Docker guide (`docs/guides/integration/docker.md` at tag 0.9.26).
- **Volume.** Mount `/data` with `AUTOMATION_DATA_DIR=/data`.
- **Networking.** Use **`network_mode: host`** on Linux, so `/xremote` pushes and the optional QLC+ OSC feedback listener (inbound UDP) work without NAT surprises. Bridge networking is **UNVERIFIED** for these UDP flows.

### 14.3 Wall-panel kiosk (Raspberry Pi)

Follows `[SEC §3]`.

- **OS.** Raspberry Pi OS (Bookworm or Trixie) with labwc. Install `chromium` (not `chromium-browser`, which is a transitional package) and optionally `swayidle` and `wlopm` `[SEC §3.1]`.
- **Autostart.** `~/.config/labwc/autostart` runs `/usr/local/bin/panel-kiosk &`, optionally preceded by `swayidle -w timeout 1800 'wlopm --off \*' resume 'wlopm --on \*' &` for OS blanking after the in-app dimming `[SEC §3.2, §3.4]`.
- **`deploy/kiosk/panel-kiosk.sh`** is the research launcher, renamed. It:
  - reads `SERVER` from `/etc/panel-kiosk.conf`;
  - waits for `$SERVER/healthz`;
  - opens **`$SERVER/kiosk`**, which routes the device to its panel or to `/pair`;
  - uses a persistent `--user-data-dir`, `--kiosk --noerrdialogs --disable-infobars --no-first-run --start-maximized --hide-crash-restore-bubble --disable-pinch --disable-features=OverscrollHistoryNavigation --password-store=basic --check-for-update-interval=31536000`;
  - relaunches Chromium if it exits.

  Several flags and the `Preferences` fix are **UNVERIFIED** on Chromium 155 on a Pi `[SEC §3.2, §8]`.
- **Do not put the pairing token in the URL** `[SEC §2.0]`.
- **Overlay FS.** If it is enabled, keep the Chromium profile on a writable partition, or use `allowlist` mode (open decision 4) `[SEC §8]`.
- **Pairing.** On first boot the kiosk shows `/pair`. An admin opens Panels → Gym → "Pair a kiosk" and types the code on the panel.
- **Physical hardening.** The kiosk sits in a public gym, and `--kiosk` alone does not stop a plugged-in keyboard.
  - Empty the labwc keybindings for the kiosk user, so there are no terminal or launcher shortcuts.
  - Disable SSH password login and use keys.
  - Use an enclosure that covers the USB ports.
  - Rely on the launcher loop to relaunch Chromium if someone closes it.
  
  A shell on the kiosk exposes only that panel's pairing cookie, which an admin revokes in one click.
- **Long-lived pages.** The main page can stay open for weeks. The panel cookie slides only on page loads (§9.6), so schedule a nightly `reload` push (for example 03:00) as housekeeping. It also limits browser memory creep. As built: `lifespan.nightly_panel_reload` at `server.panel_reload_hour` (default 3, local time) reloads every panel socket opened before that moment, skips sockets with a live PIN elevation and retries them every 5 minutes. After an update, pages reload through the build id instead: `<version>+<digest of the installed package files>` (`lifespan.build_id`), which changes with every install of changed code.

---

## 15. Build order (milestones)

| # | Deliverable | Done when |
|---|---|---|
| M0 | Repo scaffolding: `pyproject.toml` changes (§3), ruff and pytest config, CI, `settings.py`, data dir, `secrets.py`, CLI skeleton (`serve`, `init`, `check`), `/healthz` | CI is green and `uv run automation-server serve` answers `/healthz` |
| M1 | Core: `core/model.py`, `state.py`, `controls.py`, `reconcile.py`, `validate.py`; `drivers/base.py`, `sim.py`, `manager.py`; DB tables, migrations, repo, seed import/export | Service tests (§12) pass with `sim`, and the demo seed imports |
| H | **Hardware spike, run in parallel with M1 (about half a day on site, using the research scripts `x32lib.py` and `qlcplus_client.py`).** Check that the X32 replies from 10023 to a connected socket; whether a second socket's SETs are echoed to the `/xremote` socket (Companion's method, critic review C11); the safe SET→GET delay; QLC+ version; OSC pulse to a Toggle button in a Solo Frame; `FUNCTION` pushes for VC-started functions; GM over OSC; which X32 DCAs and matrices the gym actually uses. | The §17 X32 and QLC+ items have answers, and open decisions 1 and 2 are settled *before* M3 builds on them |
| M2 | Web shell: `create_app` wiring, middleware, theme Beforeware, brand CSS, `/panel/{slug}` and the advanced page against `sim`; live protocol, `LiveSocket`, fader, tiles, idle, guard; open auth mode | The demo runs end to end on a real Pi kiosk: slider feel, reconnect, theme and CSP checked in a browser |
| M3 | Real drivers and simulators: `x32.osc`, `qlcplus.osc`, `qlcplus.ws`, binding roles (hybrid), health chips, `reassert_on`, discovery | Driver contract tests pass in CI, and a manual run works against the simulators |
| M4 | Auth: users CLI, login, sessions, CSRF, throttles, `/setup`; pairing and allowlist; PIN, elevation and sweeper; audit | Web security tests pass |
| M5 | Admin UI: dashboard (live), Panels, Controls, Devices, Users, Security, Audit, Settings, Brand, System | An admin can rebuild the site seed by hand through the UI |
| M6 | Deploy: systemd unit, kiosk files, runbooks, the site's instance pack; on-site acceptance (§17) | Every §17 item is recorded, then go-live |

---

## 16. Open decisions (the owner's call)

1. **QLC+ transport for the first site.** Options: (a) OSC only: assumed state, and a desk-side change can leave the panel wrong; (b) OSC commands with WS read-back; (c) WS only. **Recommendation: (b), as seeded.** It honours "over OSC" and keeps the show file drivable by a show controller (the `/show/look/<slug>` paths), and the panel still shows *confirmed* lighting state with QLC+ health `[QLC §4]`. If the web server proves unstable on the gym PC (check it in the §17 48-hour soak), set `qlc_ws.enabled = false` and the system runs as (a).
2. **QLC+ version and shared hardware.** Which QLC+ version is the gym running, and does the gym share another room's X32 or QLC+ (relevant for coexisting with other controllers and for the four `/xremote` slots)? **Recommendation:** upgrade to QLC+ 4.14.4 `[QLC §1]` and give the gym its own instances. If they are shared, plan the v2 interlock.
3. **Server host.** **Recommendation:** a dedicated small always-on box on the AV VLAN: a Raspberry Pi 5 (4 GB+) or a fanless x86 mini-PC. Not the QLC+ PC, so a lighting-PC reboot doesn't take down the panels. The choice sets the argon2 profile (`auto` handles it) `[SEC §1.1]`.
4. **Panel authorization mode and kiosk filesystem.** **Recommendation:** `pairing`, with Overlay FS **off** on the kiosks or the Chromium profile on a writable partition. Choose `allowlist` only if the kiosks must be read-only `[SEC §2.0, §8]`.
5. **Number and placement of wall panels.** The seed has one panel, `gym`. **Recommendation:** one slug per physical wall location (`gym-north`, `gym-stage`) sharing the same controls. Each extra panel is just a DB row.
6. **Kiosk display hardware.** **Recommendation:** landscape at ≥ 1024×600, and preferably 1280×720/800 touch, which is the layout's design target. Portrait is supported. Confirm before UI polish in M2.
7. **Public-page limits.** **Recommendation:** the main page shows lights plus master volume and mute only, with volume capped at 0 dB (`max_level = 0.75`). Zones, brightness and +5 dB sit behind the PIN, and "Off" is hold-to-confirm. Tune the cap on site.
8. **PIN policy.** **Recommendation:** one 6-digit site-wide PIN in v1, rotatable in admin, with per-panel overrides available. Named per-operator PINs (so the audit log records *who*) can come in v1.1 if wanted `[SEC §2.1]`.
9. **HTTPS on the LAN.** **Recommendation:** plain HTTP on an isolated AV VLAN for v1, with `server.https=false`. HTTPS also enables `Sec-Fetch-Site` and `__Host-` cookies `[SEC §1.2–1.3]`.
   - **Caveat (critic review C6):** §2 shows admins on "site LAN / Wi-Fi". Over plain HTTP, admin passwords and session cookies then cross a shared Wi-Fi network in clear text. Pick one of two options:
     - (a) Restrict `/login`, `/setup` and `/admin` to wired or AV-VLAN source networks with a new `security.admin_cidrs` setting. This is cheap and checked in the auth Beforeware.
     - (b) Put Caddy in front with `tls internal`, and install its root certificate on admin devices. Caddy passes `Host` through unchanged and sets `X-Forwarded-For` (https://caddyserver.com/docs/caddyfile/directives/reverse_proxy), so the Origin==Host check keeps working. Configure `forwarded_allow_ips` (§9.6).
   - Kiosks can stay on HTTP in either case.
10. **Branding editable in the admin UI?** **Recommendation:** not in v1. Branding lives in `config.toml` plus `brand/`, set once per org by the integrator, and the admin shows a preview. Make it editable in v1.1 if non-technical orgs will self-onboard.
11. **Product name and identifiers.** **Recommendation:** keep the neutral `automation_server` / `automation-server` / `AUTOMATION_` / `as_`, with the default UI name "Control Panel". Rename now, before v1, if you want a product name, because it touches env vars, cookies and unit names.
12. **License for this repo.** Reuse by other orgs needs a license. **Decided:** MIT (`LICENSE`); the repository is public.
13. **Scheduled actions** (lights off at closing time, panels asleep overnight). **Recommendation:** defer to v1.1. The live protocol already reserves `sleep`/`wake`. **As built (v1.1):** timed commands in `core.schedules` (schema v3 `schedules` table, Admin → Schedules): select a look or set a mute once or weekly (optional date range) in the server's time zone; see `docs/runbooks/operations.md#schedules`. Panel `sleep`/`wake` stay reserved.

---

## 17. Pre-go-live hardware checklist (carried from research UNVERIFIED items)

**X32** `[X32 §13]`:

- Replies come from UDP 10023, so the connected socket works.
- Behaviour of `,i` sent to a fader. Never send it.
- Safe delay between a SET and its confirming GET.
- Sustained message rate.
- Whether `/load ,si scene` and recalls push changes.
- Whether X32-Edit or Mixing Station consume `/xremote` slots, and what a fifth client sees.
- Whether SETs sent from a second local socket are echoed to our `/xremote` socket, as Companion relies on (`Companion main.ts:248-249` `[X32 §4.1]`). If they are, own-write confirmation can use that echo instead of the delayed GET (critic review C11).

**QLC+** `[QLC §7, §2.8]`:

- `FUNCTION` pushes for VC-button-started functions in the Solo Frame (the read-back path).
- OSC Toggle pulses on the real `.qxw`, and slider "values catching".
- GM input binding over OSC.
- `setFunctionStatus` in Design mode (only relevant for WS commands).
- WS stability on the gym PC over a 48-hour soak.

**Kiosk** `[SEC §8]`:

- Chromium 155 flags and the "Restore pages?" suppression.
- Whether the wake touch reaches the page.
- Touch Display backlight path.
- `light-dark()` rendering, slider feel, and reconnect after a Wi-Fi drop.
- **Tap-to-jump on the native range input.** Does a tap on the fader track jump the volume straight to that point, for example from −30 dB to the 0 dB cap? If `fader.js` cannot limit grabs to the thumb, replace the native input with a custom `role="slider"` element (critic review C5).
- What `prefers-color-scheme` Chromium reports under labwc on Pi OS. This only affects the system-themed `/pair` page.

**Server host:**

- The service starts under `ProtectHome=yes` with the interpreter under `/opt` (§14.1).
- `chrony` keeps the server and kiosks in step with no internet.
- The unit restarts on its own after 10 deliberate crashes in a row.

**Web:** CSP `script-src 'self'` and `connect-src 'self'` with real htmx and the panel socket.

---

## Appendix A. Verification done for this document

Scratch environment: a temporary `arch-verify/` directory outside the repository (not kept), Python 3.13.11 (the project's `.python-version`). Installed versions: python-fasthtml 0.14.13, fastapi 0.146.0, starlette 1.9.0, uvicorn 0.54.0, pydantic-settings 2.16.0, pwdlib 0.3.1, argon2-cffi 25.1.0, sqlmodel 0.0.48, SQLAlchemy 2.1.5, python-osc 1.10.2, websockets 17.2, tomli-w 1.2.0.

| # | Claim in this doc | Result | Evidence |
|---|---|---|---|
| A1 | Research prototypes still pass on 3.13 | `fasthtml-fastapi-proof` 1 passed; `qlcplus-proto` 7 passed; `x32-osc-lab` 23/23 | copies in `arch-verify/rerun/` |
| A2 | FastAPI WS route before the mount: lifespan state and session readable; command → optimistic broadcast to two sockets → ack → confirmed broadcast; idempotent scene select; JSON API 404; theme defaults per surface; TrustedHost 400; lifespan runs once | 10/10 tests pass | `arch-verify/proto/app.py`, `test_app.py` |
| A3 | Under real uvicorn: close-before-accept → HTTP 403; accept, then error frame, then close 4401 → client sees frame and code 4401; a WS route added after the mount is shadowed (403); `/ws/panel/` with an empty slug is rejected | Observed | `proto/uv_check.py`, `proto/uv_check2.py` |
| A4 | pydantic-settings: TOML at a runtime data dir, env beats TOML, `AUTOMATION_SERVER__PORT` nesting, missing file → defaults | Pass | `test_app.py::test_settings_*`; `TomlConfigSettingsSource.__init__(settings_cls, toml_file, …)` at `pydantic_settings/sources/providers/toml.py:37-45` |
| A5 | SQLModel on SQLite: WAL on, foreign keys enforced, `user_version` writable | Pass | `test_app.py::test_sqlmodel_wal_fk` |
| A6 | pwdlib profile upgrade (m=19456 → m=65536) via `verify_and_update`; peppered PIN verifies only with the right pepper | Pass | `test_app.py::test_pwdlib_and_pin_pepper` |
| A7 | FastHTML runs sync `before` functions in a threadpool | Confirmed in source | `fasthtml/core.py:330-331` (`_handle`), `541-544` (`_wrap_call`), `766` (Beforeware call) |
| A8 | The uv_build wheel includes `src/automation_server/static/**` | Confirmed | `arch-verify/buildchk` wheel listing |
| A9 | The first site's seed TOML parses with `tomllib`; every device and control reference resolves; X32 addresses pass the §5.3 allowlist; caps 0.75 → step 767 (−0.01 dB) and 0.875 → step 895 (+4.995 dB) | Pass | the spike's copy of the seed plus an inline check |
| A10 | QLC+ OSC channel hashes for the seed paths: gym-full 11358, gym-half 52146, gym-game 21000, gym-off 30635, `/gym/master` 51371 (raw; the UI shows +1). | Recomputed with `drivers/qlcplus/hashing.py` and an independent CRC-16/X-25 (CRC check value `0x906E` in `tests/unit/test_qlc_hashing.py`) when the look paths moved to `/show/look/` | inline run |
| A11 | `tomli_w.dumps` round-trips through `tomllib`; tomli-w 1.2.0 is MIT; pwdlib is MIT; sqlmodel is MIT | Pass / PyPI JSON | inline run; `pypi.org/pypi/<pkg>/json` |
| A12 | pytest 9.1.1 accepts `[tool.pytest.ini_options] asyncio_mode = "auto"` (pytest-asyncio 1.4.0) | Pass | `arch-verify/pt/` |
| A13 | CI versions: `actions/checkout` v7.0.1, `astral-sh/setup-uv` v10.3.0 (inputs `version`, `enable-cache`), uv latest 0.13.1 (local 0.9.26), ruff-pre-commit v0.17.1 | Confirmed | `gh api repos/<owner>/<repo>/releases/latest`; setup-uv `action.yml` at v10.3.0 |
| A14 | uv Docker patterns (`COPY --from=ghcr.io/astral-sh/uv:<ver>`, `--no-install-project`, `UV_COMPILE_BYTECODE`, `UV_LINK_MODE=copy`, cache mounts) | Confirmed | `astral-sh/uv` `docs/guides/integration/docker.md` at tag 0.9.26 |
| A15 | CSP3: `'self'` matches same-host `ws:` from an `http:` origin | Confirmed in spec text (browser behaviour UNVERIFIED) | https://w3c.github.io/webappsec-csp/ §6.7.2.8 step 4.2.2.2 |

---

## Critic review

- **Date:** 2026-10-18.
- **Scope:** this document checked against the four research notes and against the owner's request. The checks covered failure modes, security, white-label leaks, kiosk UX, testability, Pi deployment and requirement coverage.
- **Method:** primary sources and installed library source in the scratch venv (`<scratch>/arch-verify/.venv`, the same versions as Appendix A), plus the extra checks V1–V10 below.
- **Fixes:** fixes marked **applied** are already in the body. The section numbers point to where.

### Findings fixed in the body

| ID | Sev. | Area | Problem | Fix (applied) |
|---|---|---|---|---|
| C1 | High | Failure mode | §7.3 suppressed a repeat `select` only when CONFIRMED or ASSUMED. Two people tapping "Full" within the 2 s PENDING window, or one double-tap past the 600 ms client guard, sent two OSC pulses. On a QLC+ Toggle button the second pulse turns the look **off**. | PENDING added to the no-op set (§7.3); test added (§12). |
| C2 | High | Security | Elevation was keyed by panel id `[SEC §2.2]`. That elevates every browser on the slug: a second kiosk on the same wall, or, in `open` mode, anyone on Wi-Fi who opens `/panel/gym/advanced` while the wall panel is elevated, gets advanced controls with no PIN. | Elevation is bound to a random `as_elev` cookie and to the holder's credential (§9.5); route map and caps table updated (§4.3, §6.5); test added (§12). |
| C3 | Medium | Security | The PIN throttle key `panel:<id>` let an `open`-mode attacker lock the real wall panel out of PIN entry, which is a DoS, with no site-wide backstop for a PIN shared by all panels. `POST /pair` (10⁶ codes) was throttled with an unstated key. | Throttle per `(panel, holder)` plus a site-wide alert and floor (§9.5). Pairing is throttled per IP **and** globally, and outstanding codes are burned after 10 failures (§9.6). |
| C4 | Medium | Contradiction | `reassert_on` promised to "re-send the last commanded value", but §7.1 said no state is persisted. After a server restart there was nothing to re-send, so a QLC+ restart left the Grand Master at 255 (`[QLC §2.8]`: the GM resets on project load and is write-only on 4.x). | New `control_memory` table; the first ONLINE after startup re-asserts (§6.2, §7.1, §8.1, §8.4). |
| C5 | High (safety) | Kiosk UX | A native `<input type=range>` may jump to the tapped point. A passer-by tapping the top of the track could take the PA from −30 dB to the cap in one frame. | Thumb-only grab, or a custom `role="slider"` element (§11.2). Added to §17 as **UNVERIFIED**. The server-side rise limit is recommendation R1. |
| C6 | Medium | Security / contradiction | §2 shows admins reaching the server from "site LAN / Wi-Fi", while open decision 9 assumed plain HTTP on an isolated AV VLAN. Admin passwords would cross shared Wi-Fi in clear text. | Decision 9 now offers `security.admin_cidrs` or Caddy `tls internal` (§16). Proxy settings `forwarded_allow_ips` added (§9.6, §14.1). |
| C7 | Medium | Offline / CSP | `docs_url="/api/docs"` serves Swagger UI from jsDelivr with an inline `<script>` (V6). That breaks goal 5 (no CDN) and CSP `script-src 'self'`, and FastAPI's built-in docs routes are not behind any auth dependency. | Built-in docs disabled; admin-gated `GET /api/openapi.json`; dev-only flag for vendored Swagger (§4.1, §4.3). |
| C8 | Medium | Security | WebSocket auth ran only at the handshake. An admin socket kept streaming the audit tail after logout, session kill or user disable. | Rule 8: user sockets are re-checked every 60 s and closed at once on revocation; elevation is checked per command (§4.2). |
| C9 | Medium | Theming / contradiction | The kiosk theme was a 1-year cookie that always beat the admin's per-panel default, so "admins can change the per-panel default" did nothing on a kiosk that had a cookie. A read-only or Overlay-FS kiosk (open decision 4) would also lose it at every reboot. | The kiosk theme is stored server-side in `panels.theme` (default dark). The advanced page and admin set it, and a `theme` push applies it live (§0, §6.1, §6.6, §7.6, §8.4, §10.2). The requirements still hold: panel and advanced pages default to dark, all other pages (including `/pair` and `/kiosk`) default to system, and light/dark/system are all available. |
| C10 | Medium | Pi deployment | (a) The venv's interpreter is a symlink into `~/.local/share/uv/python` (V2), which `ProtectHome=yes` blocks, so the unit cannot start. (b) systemd gives up after 5 starts in 10 s (V4). (c) `uv sync` and `git pull` need internet and a deploy key, but goal 5 assumes no internet. (d) With no NTP or RTC, wall-clock session expiry and the panel clock drift. (e) Backups lived on the same SD card. | `UV_PYTHON_INSTALL_DIR=/opt/…`; `StartLimitIntervalSec=0`; deploy-key and offline-install notes; `chrony` plus `snapshot.now`; off-box backups (§11.2, §14.1, §17). |
| C11 | Opportunity | X32 | The design confirms its own writes with a GET 250 ms later, and that delay is **UNVERIFIED**. Companion, a production X32 client, instead sends SETs from a second socket so the console echoes them to its `/xremote` socket (`Companion main.ts:248-249` via `[X32 §4.1]`). This is not the unsafe pattern of sending from one socket and listening for the replies on another, because each socket still reads its own replies. | Added to §17 and to milestone H; adopt it if the hardware confirms (R3). |
| C12 | Medium | Failure mode | With QLC+ fully down, `qlc_osc` stayed UNKNOWN (always "available") and the feedback device was offline. Commands went ASSUMED and tiles lit as if the command had worked. | `health_from = "qlc_ws"` caps `qlc_osc` at DEGRADED: the chip says "no feedback" and commands are still sent (§5.4, §6.6). |
| C13 | Medium | Robustness | uvicorn's default `ws_max_size` is 16 MiB (V5), and there was no per-connection command rate limit or socket cap. One misbehaving client on the LAN could flood the X32 path or exhaust a Pi. | `ws_max_size=65536`, pydantic validation with close 1008, a 40/s token bucket, and 8 sockets per IP (§7.5, §14.1). |
| C14 | Low | Security | UDP state could be spoofed by other LAN hosts through the X32 unconnected-socket fallback and the QLC+ feedback listener. | Source-IP filtering (§5.3, §5.4); robustness tests (§12). |
| C15 | Low | Failure mode | Panels sending `toggle` for mute: two simultaneous toggles cancel out. | Panels and admin send absolute `set`; `toggle` is API-only (§6.2). |
| C16 | Low | Gap | `open` mode had no way for `/kiosk` to pick a panel, and the route map required a credential that `open` mode does not have. | `/kiosk?panel=<slug>`; access columns cover `open` mode (§4.3). |
| C17 | Low | Security | It was unclear whether `hello.section` could grant advanced access, and what an advanced page should do when elevation is lost across a restart. | `section` is a hint only; a snapshot with `active:false` sends the page home (§7.6). |
| C18 | Low | White-label | The denylist scanned `src/` only. `deploy/` ships to every org, and the research prototypes use the `protosrv` codename (`protosrv_panel`, `PROTOSRV_DATA_DIR`, `protosrv.drivers`). | `deploy/` scanned; the codename is on the denylist, matched as a whole word (§10.4). |
| C19 | Low | Hardening | Missing: `Cache-Control: no-store` on authenticated pages; a CSP-safe way to set dynamic styles; `__Host-as_panel` under HTTPS. | §9.6, §9.7 (MDN cite, V8). |
| C20 | Low | Kiosk | No physical or keyboard hardening for a kiosk in a public gym, and no way to slide the panel cookie on a page that stays open for weeks. | Hardening bullets and a nightly `reload` (§14.3). |
| C21 | Process | Risk ordering | The riskiest unknowns were hardware facts that could change the design: the X32 reply port, Toggle-in-Solo-Frame over OSC, `FUNCTION` pushes for VC-started functions, and GM over OSC. They were only checked at M6. | New milestone **H**, a half-day hardware spike run in parallel with M1 (§15). |
| C22 | Low | Testability | No tests for the new invariants, for driver `start()` against an unroutable host, or for decoding hostile datagrams. | Service, Web and Robustness rows extended (§12). |
| C23 | Nit | Wording | §8.1 attributed "branding in `config.toml`" to "the task". The owner never specified that. | Reworded (§8.1). |

### Recommendations not applied (owner's call)

- **R1. Server-side rise limit and cap semantics for public panels (C5).**
  - Add `params.max_rise_per_s` for non-elevated panel actors, for example 0.25/s normalized (about 10 dB/s in the X32's top segment `[X32 §6.3]`). Apply it in `ControlService` next to the coalescer. Users and elevated panels are exempt.
  - Change the cap rule to "a panel may never *raise* above its cap": `applied = min(value, max(cap, current))`. Today, a public-panel touch while an engineer has the main at +5 dB clamps it down to the 0 dB cap mid-event.
- **R2. Device-flow pairing.** The kiosk shows a short code and polls. An admin types the code into Admin → Panels on their own phone and picks the slug. This removes the only unauthenticated brute-forceable endpoint (`POST /pair`) and the need to type on the panel. Keep the current flow if a hands-on pairing step is wanted.
- **R3. X32 own-write confirmation through Companion's second-socket echo (C11),** with the delayed GET as fallback when the echo never arrives (for example no `/xremote` lease). Decide after milestone H.
- **R4. Trim v1. The document is broader than one gym needs.** Candidates, largest saving first:
  1. M5's full Controls/Options/Bindings form editor becomes v1.1. In v1 the admin edits panels, placements, caps, theme, users, PIN, pairing and device connection fields in the UI. Controls and bindings change through `seed import` with validation and a diff preview, and `seed export` keeps them in git. This is the biggest single UI cost.
  2. Drop Docker (§14.2) until someone asks for it.
  3. CLI-only bootstrap: drop `/setup` (§9.3).
  4. Defer per-panel PIN overrides (keep the schema column).
  5. Built-in drivers only. Entry-point loading (§5.2) waits until a second org needs a plugin.
  6. Defer the `qlcplus.ws` `widget:<caption>` and `stop-group` addresses; the seed uses neither.
  7. In `/api/v1`, keep `/status` and `/controls/{id}/actions` and defer the rest.

  Keep: both QLC+ transports (the owner asked for OSC, and WS is the only source of confirmed lighting state), the simulators (CI depends on them), and `allowlist` mode (the Overlay-FS fallback).
- **R5. Repository hygiene for white-label reuse.**
  - Done: the first site's instance pack (LAN addresses, DCA map, brand) lives in its own private repository. This repository ships only neutral packs (`examples/demo`, and `examples/sample-site` with RFC 5737 addresses), and the first site's names and addresses are kept out of `src/` and `deploy/` by a denylist in that private repository (`BRAND_DENYLIST_EXTRA`, §10.4), not by digests here, which a guess could confirm.
  - Add the `detect-private-key` and `check-added-large-files` hooks from `pre-commit/pre-commit-hooks` (both ids exist in its `.pre-commit-hooks.yaml`; latest tag `v6.0.0`, checked with `gh api`) next to `check-toml` in §13.
- **R6. UI strings in one module** (`web/strings.py`), so a brand pack can override wording or language later. Control labels are already data.
- **R7. Server storage.** Prefer an SSD/NVMe-backed Pi 5 or a mini-PC over an SD card for `app.db` (open decision 3). Keep SQLite's default `synchronous` level, because the write volume is tiny and durability across power cuts matters more than throughput.

### Requirement trace (owner's request → this document)

| Requirement | Where | Status |
|---|---|---|
| GitHub repo on `jduncan8142` | §13 | Exists: `jduncan8142/automation-server`, public, default branch `main` (V10) |
| Python, uv, FastAPI, FastHTML | §0, §3, §4 | Covered. Python ≥ 3.13 follows `pyproject.toml`; the workflow's "3.12+" brief is looser |
| Serves the wall-panel SBC pages | §4.3, §11.2, §14.3 | Covered |
| Admin interface with login | §9.1–§9.4, §11.5 | Covered |
| Advanced controls page behind a PIN | §9.5, §11.3 | Covered; elevation binding fixed (C2) |
| First controls: the first site's lights and volume | §6.6 | Covered; all addresses are placeholders to confirm in milestone H |
| QLC+ and X32 over OSC now | §5.3, §5.4 | Covered. QLC+ WS read-back is an addition (open decision 1) |
| A show controller later | §5.6 | Slot only. It needs a control API on the controller's side |
| Easy to white-label | §10 | Covered; strengthened (C18, R5, R6) |
| Sleek, modern, easy to navigate | §11 | Design rules defined; feel is **UNVERIFIED** until M2 on a Pi |
| Light, dark and system modes | §10 | Covered: header toggle on app pages; advanced page and admin for panels |
| Panel and advanced pages default to dark | §10.2 | Covered (`panels.theme` default `dark`) |
| All other pages default to system | §10.2 | Covered, including `/pair` and `/kiosk` |

### Verification done for this review

| # | Claim | Result | Evidence |
|---|---|---|---|
| V1 | Every locked runtime dependency has binary wheels for a 64-bit Pi on Python 3.13 | Pass for 38/38 platform-applicable packages; only `httpx2-jsfetch` is excluded, and it is emscripten-only (`uv.lock:405`). x86_64 also passes. | `uv export --locked --no-dev`, then `uv pip compile --only-binary :all: --python-platform aarch64-unknown-linux-gnu --python-version 3.13`; outputs in `<scratch>/critic/out-*.txt` |
| V2 | uv venvs symlink to a managed interpreter under the installing user's home | Confirmed: `.venv/bin/python → ~/.local/share/uv/python/cpython-3.13.11-linux-x86_64-gnu/bin/python3.13`; `uv python install --install-dir` documents `UV_PYTHON_INSTALL_DIR` | `ls -l .venv/bin/python`; `uv help python install` (uv 0.9.26) |
| V3 | Debian `python3`: bookworm 3.11.2-1+b1, trixie 3.13.5-1 | Confirmed | packages.debian.org search for `python3` |
| V4 | systemd defaults to 5 starts in 10 s; `StartLimitIntervalSec=0` disables the limit | Confirmed | `systemctl show` (systemd 259); `man systemd-system.conf`; `man systemd.unit` |
| V5 | uvicorn 0.54.0: `ws_max_size` defaults to 16 MiB; server pings every 20 s | Confirmed | `uvicorn/config.py:207-210` |
| V6 | FastAPI 0.146.0 docs load Swagger and ReDoc from jsDelivr and use an inline script | Confirmed | `fastapi/openapi/docs.py:79,92,164-167,236` |
| V7 | Starlette 1.9.0 re-sends the session cookie only when the session is modified, and `unsign(max_age=…)` enforces the absolute lifetime. TrustedHost compares the host without the port. | Confirmed | `starlette/middleware/sessions.py:53,67,79`; `trustedhost.py:41,50` |
| V8 | CSP `style-src` does not block direct `element.style` writes, but does block `setAttribute('style')` and `cssText` | Confirmed (MDN); `setProperty` not stated, so **UNVERIFIED** | https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Security-Policy/style-src |
| V9 | Caddy `reverse_proxy` passes `Host` through unchanged and sets `X-Forwarded-For`, `-Proto` and `-Host` | Confirmed | https://caddyserver.com/docs/caddyfile/directives/reverse_proxy |
| V10 | Branch protection is available on the repo | `main` is the default branch. `GET …/branches/main/protection` returned 404 "Branch not protected", not a plan-upgrade refusal, so the §13 ruleset *appears* available; confirm when enabling it (public repositories always have it). | `gh api repos/<owner>/<repo>[/branches/main/protection]` (checked before publication) |

**Still UNVERIFIED after this review** (all tracked in §17): native range tap-jump behaviour, the Companion-style X32 echo, the wheelhouse install procedure, `style.setProperty` under CSP, and what `prefers-color-scheme` Chromium reports under labwc.
