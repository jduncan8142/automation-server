# Automation Server

A white-label control server for rooms: **touch wall panels** on small SBC kiosks, an **admin console**
with sign-in, and a **PIN-gated advanced page** — driving lighting (QLC+) and audio (Behringer X32 /
Midas M32) directly. It runs as one process on a Raspberry Pi
or a mini-PC on an isolated AV network, with nothing loaded from the internet at runtime.

The code is brand-neutral; an organisation's name, colours, logos, devices and panels live in its
instance data directory, created from an instance pack. [`examples/sample-site/`](examples/sample-site/) is a
fictional worked example (QLC+ and an X32, documentation addresses); real sites keep
their packs in their own private repositories.

## Features

- **Wall panels** (`/panel/<slug>`): one screen for the common case — lighting looks as big tiles
  (hold-to-confirm for "Off"), master volume with a dB readout and a hard cap, mute. Live state from the
  devices (changes made at the desk show up), honest status (pending / confirmed / assumed / error),
  automatic reconnect, idle dimming, dark by default.
- **Advanced page** behind a site PIN: zone faders, brightness, a higher volume cap and the panel's
  theme. The elevation is bound to one panel and one browser and times out (2 min idle, 15 min max).
- **Custom touch slider**: relative drag (a tap never jumps the volume), keyboard and screen-reader
  support, "never raise above the cap" semantics.
- **Admin console** (`/admin`): live dashboard (device health, connected panels, live controls, activity),
  panels and kiosk pairing, controls/options/bindings editor, devices, users, security (PIN, lockouts),
  audit log, settings, brand preview, system (backup download, seed export, validation).
- **Devices** through one driver interface: `x32.osc`, `qlcplus.osc` (OSC commands to Virtual Console
  buttons), `qlcplus.ws` (web API read-back, discovery, health) and an in-process `sim` device.
  Protocol simulators for every real driver. More drivers plug in through an entry point.
- **Security**: Argon2id passwords (NIST 800-63B policy), server-side sessions, CSRF/Origin checks,
  login/PIN/pairing throttles, strict CSP (`script-src 'self'`, no inline scripts or styles), optional
  admin-network restriction, audit log. Kiosks pair with a one-time code and a revocable cookie.
- **Theming**: light / dark / system on every page with no flash; kiosk themes stored per panel.
- **Operations**: systemd unit with sandboxing and resource limits, idempotent installer (stops the
  service while it updates, remembers its paths), Raspberry Pi kiosk launcher with a locked-down
  Chromium policy, nightly database backups, offline-friendly time sync.

## Screenshots

Design reference (the approved mockups in [`docs/design/`](docs/design/README.md); screenshots of the
running app replace these once the v1 UI is complete):

| Wall panel (dark) | Wall panel (light) |
|---|---|
| ![Wall panel, dark](docs/design/shots/kiosk-panel-dark.png) | ![Wall panel, light](docs/design/shots/kiosk-panel-light.png) |
| **Advanced page** | **PIN sheet** |
| ![Advanced page](docs/design/shots/kiosk-advanced-dark.png) | ![PIN sheet](docs/design/shots/kiosk-pin-dark.png) |
| **Admin console (light)** | **Admin console (dark)** |
| ![Admin, light](docs/design/shots/admin-light.png) | ![Admin, dark](docs/design/shots/admin-dark.png) |

## Quick start (server on a fresh VM)

One line on a new Ubuntu 24.04 LTS VM (or Debian / Raspberry Pi OS) installs the server as a systemd
service with the demo pack; run it again to update:

```bash
curl -fsSL https://raw.githubusercontent.com/jduncan8142/automation-server/main/deploy/bootstrap.sh | sudo bash
curl -fsSL https://raw.githubusercontent.com/jduncan8142/automation-server/main/deploy/bootstrap.sh | sudo bash -s -- --pack /path/to/site-pack
```

The repository is public, so no credentials are needed; a private fork uses the token form in
[install-server.md](docs/runbooks/install-server.md#one-line-install), which keeps the token out of
shell history and process lists. Then follow the printed next steps (first admin, PIN, kiosk pairing).

## Quick start (development, simulated devices)

Needs [uv](https://docs.astral.sh/uv/) (it fetches Python 3.13 if needed).

```bash
uv sync                                                   # create .venv with dev tools
uv run automation-server init --from examples/demo        # data dir ./instance: config, seed, secrets
uv run automation-server user create admin --role admin   # prompts for a password (15+ characters)
uv run automation-server serve                            # http://127.0.0.1:8000
```

- **Admin console**: <http://127.0.0.1:8000/admin> (sign in with the user you created).
- **Kiosk**: <http://127.0.0.1:8000/kiosk> sends an unpaired browser to `/pair`. Issue a code with
  `uv run automation-server panel pair-code main` (or Admin → Panels → Pair a kiosk) and type it there;
  the browser then shows the demo panel at `/panel/main`. Signed-in users can open `/panel/main` and its
  advanced page directly.
- **Advanced page PIN**: `uv run automation-server pin set`.
- **Protocol simulators**, to run the real drivers without hardware (point a test instance's devices at
  `127.0.0.1`):

  ```bash
  uv run automation-server simulate x32            # UDP 10023
  uv run automation-server simulate qlcplus --seed examples/sample-site/seed.toml
                                                   # one linked QLC+: OSC input on UDP 7700 + web API on
                                                   # ws://127.0.0.1:9999/qlcplusWS, with the seed's looks
  uv run automation-server simulate qlcplus-ws     # web API only (demo show, or --seed FILE)
  uv run automation-server simulate qlcplus-osc    # OSC input only, prints QLC+ channel numbers
  ```

  `simulate qlcplus` builds the seed's QLC+ functions, one Solo Frame of Toggle buttons per scene
  group and the Grand Master input, and links them as QLC+ does: an OSC look pulse starts its function
  and the web API reports it, so looks go *pending → confirmed* exactly as on site. Add
  `--password-file FILE` when the test instance's `qlcplus.ws` device has a `secret`.

Use `--data-dir DIR` (before the command) or `AUTOMATION_DATA_DIR` for another instance;
`uv run automation-server --help` lists every command (`check`, `seed import|export`, `user ...`,
`pin set`, `panel pair-code`, `simulate ...`).

## Configuration

| Where | What | Applies |
|---|---|---|
| `<data_dir>/config.toml` (+ `AUTOMATION_<SECTION>__<KEY>` env vars) | `[server]` host, port, `allowed_hosts`, `trusted_origins`, `https`; `[brand]` names, accent, logos, fonts; `[security]` session timeouts, Argon2 profile, `admin_cidrs`, `/setup` page; `[seed]` path | restart |
| `<data_dir>/seed.toml` | devices, controls, options, bindings, panels — imported once into an empty DB | first run / `seed import` |
| Admin console (SQLite `app.db`) | everything above after import, plus users, PIN, panel auth mode, timeouts | live |
| `<data_dir>/secrets/` | session key, PIN pepper, device passwords (`file:<name>` references) | restart |

The data directory resolves from `--data-dir`, then `AUTOMATION_DATA_DIR`, then systemd's
`$STATE_DIRECTORY`, then `./instance`. See [`examples/demo/config.toml`](examples/demo/config.toml) and
architecture §8.

## Project layout

```
src/automation_server/
  app.py lifespan.py settings.py cli.py services.py   # wiring: FastAPI outer app, FastHTML mounted at "/"
  core/        control model, state store, ControlService, validation, value mapping (no I/O)
  drivers/     Driver protocol, registry, manager; x32.py, qlcplus/ (osc, ws), sim.py
  simulators/  protocol-level fakes: x32, qlcplus_ws, qlcplus_osc
  live/        JSON WebSocket protocol, hub (fan-out, backpressure), panel/admin sockets
  auth/        passwords, sessions, throttles, CSRF, permissions, PIN, elevation, panel pairing
  db/          SQLite engine, tables, migrations, repository, seed import/export
  api/         /api/v1 JSON routes
  web/         FastHTML pages, components, theme beforeware, brand CSS
  static/      CSS tokens and components, ES modules, icon sprite, vendored htmx
deploy/        systemd unit, install.sh, admin CLI wrapper, kiosk launcher + installer, chrony example
examples/      instance packs: demo (neutral, simulated devices), sample-site (a fictional real-world site)
docs/          architecture.md, implementation-plan.md, adr/, runbooks/, design/, research/
scripts/       smoke.py (end-to-end check of a real server process)
tests/         unit, core, drivers, auth, web, js, guardrails, white-label
```

Domain vocabulary: [`CONTEXT.md`](CONTEXT.md). Design: [`docs/architecture.md`](docs/architecture.md),
decisions: [`docs/adr/`](docs/adr/README.md).

## Testing

```bash
uv run pytest -q                   # whole suite (JS tests in tests/js run too when node is installed)
uv run ruff check . && uv run ruff format --check .
uv run python scripts/smoke.py     # real server on a temp copy of examples/demo: /healthz, /kiosk,
                                   # pairing, panel WebSocket (hello -> snapshot, cmd -> ack), shutdown
```

CI (`.github/workflows/ci.yml`) runs lint, format, tests, the smoke test (pairing and open mode) and a
wheel build on pushes to `main` and on pull requests. Guardrail tests keep the rules machine-checked: no
org names in `src/` or `deploy/` (`tests/test_white_label.py`), no URLs to other hosts, named FastHTML
routes, no inline styles, handlers or scripts in FT components or rendered pages, the exact CSP, inert
JSON data blocks even with hostile labels (`tests/test_guardrails.py`).

## Deployment

- Server (Ubuntu 24.04 / Debian / Raspberry Pi OS, systemd): `sudo deploy/install.sh --pack /path/to/site-pack` —
  [docs/runbooks/install-server.md](docs/runbooks/install-server.md)
- Wall-panel kiosks (Raspberry Pi OS, labwc, Chromium): `deploy/kiosk/install-kiosk.sh` —
  [docs/runbooks/kiosk-setup.md](docs/runbooks/kiosk-setup.md)
- Equipment: [QLC+](docs/runbooks/qlcplus-setup.md), [X32/M32](docs/runbooks/x32-setup.md)
- Go-live checklist: [docs/runbooks/hardware-acceptance.md](docs/runbooks/hardware-acceptance.md)
- Day-to-day: [docs/runbooks/operations.md](docs/runbooks/operations.md) (updates, backups, logs,
  troubleshooting)

No Docker in v1; one uvicorn worker, always.

## White-label

Another organisation needs a new instance pack, not a code change: copy `examples/demo`, set the names,
accent colour and logos under `[brand]` in `config.toml`, describe its devices and panels in
`seed.toml`, then `automation-server init --from <pack>`. Keep its names, colour and addresses out of
`src/` and `deploy/`: add them to `tests/brand_denylist.txt` as SHA-256 digests if they may be public,
or keep them in the site's private repository and run the test there with `BRAND_DENYLIST_EXTRA` (a
digest is not a secret: a guess is confirmed with one hash). Walkthrough: [docs/runbooks/white-label.md](docs/runbooks/white-label.md).

## Show controllers

Panels reference controls, never devices, so handing the equipment to a different controller later is a
**binding edit**: same controls, same panels, same show file
([ADR 0002](docs/adr/0002-controls-bindings-drivers.md)). The QLC+ OSC look paths follow the
`/show/look/<slug>` convention, so a future show controller can drive the same show.

## Security

Report vulnerabilities privately through the repository's Security tab; see [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE). Third-party files under `src/automation_server/static/vendor/` and `src/automation_server/static/icons/` keep their own licenses (see the `LICENSE` files there).
