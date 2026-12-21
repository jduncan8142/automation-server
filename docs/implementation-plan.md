# v1 implementation plan

Companion to `docs/architecture.md` (the blueprint). This file records the owner's answers, the
integrator's resolutions of the architecture's open items, and **who owns which file** in each build
wave. Where this file and `architecture.md` disagree, **this file wins**.

## 1. Owner decisions (2026-10-18)

| Topic | Decision |
|---|---|
| Process | Build v1 now in waves with gated review (test, code review, security); commit to `main`; follow-ups become GitHub issues. |
| QLC+ transport | **Both, selectable.** `qlcplus.osc` and `qlcplus.ws` drivers both ship. The site seed (now `examples/sample-site`) sends commands over OSC (`/show/look/<slug>`) and reads state back over the WebSocket API (architecture open decision 1, option b). |
| Panel authorization | **Pairing** (default): admin issues a one-time 6-digit code in Admin → Panels; it is typed on the kiosk at `/pair`; kiosk gets a long-lived revocable cookie. `allowlist` and `open` remain as per-panel alternatives. (Critic R2 "device-flow pairing" is **not** adopted.) |
| Server host | Linux box / Raspberry Pi with systemd. **No Docker in v1.** |

## 2. Integrator resolutions of open items

| Item | Resolution |
|---|---|
| Product naming (OD 11) | Keep neutral: package `automation_server`, CLI `automation-server`, env `AUTOMATION_`, cookies `as_`, default UI name "Control Panel". |
| License (OD 12) | MIT ([`LICENSE`](../LICENSE)); the repository is public. |
| Public-page limits (OD 7) | As seeded: main page = lights + master volume/mute, cap 0.75 (0 dB). |
| PIN (OD 8) | One site-wide PIN, 6 digits default. Per-panel override: schema column only, no UI in v1. |
| HTTPS (OD 9) | Plain HTTP, `server.https=false` default. **Implement `security.admin_cidrs`** (critic C6 option a): optional list; when non-empty, `/login`, `/setup`, `/admin/*`, `/api/*` and `/ws/admin` are refused (403) from other source networks. Default empty = unrestricted. |
| Branding (OD 10) | `config.toml` + `brand/` dir only; admin Brand page is a read-only preview. |
| Schedules (OD 13) | Deferred to v1.1. **Built:** `core.schedules` + Admin → Schedules (timed looks / mutes, once or weekly). |
| Critic R1 (cap semantics) | **Adopt "never raise above cap":** for a capped actor, `applied = min(value, max(cap, current))` where `current` is the control's current known value (or `cap` if unknown). A public touch can lower an engineer's +5 dB but never raise above `max(cap, current)`. `max_rise_per_s` is deferred to v1.1. |
| Critic C5 (tap-jump) | **Custom slider, not native `<input type=range>`.** `role="slider"` element with pointer capture and **relative drag** (moving from wherever the finger lands; a tap never jumps the value), keyboard arrows/PageUp/PageDown/Home/End, `aria-valuenow/min/max/valuetext`. Vertical in strips, horizontal allowed for portrait. |
| Critic R3 (X32 echo) | Not in v1. Own-write confirmation = delayed GET (250 ms, configurable). |
| Critic R4 (trim) | Drop Docker. Keep `/setup`, keep the controls/options/bindings editor (white-label reuse needs it), keep entry-point driver loading. Defer `qlcplus.ws` `widget:<caption>` and `stop-group` addresses. `/api/v1`: `/status`, `/controls`, `/controls/{id}`, `/controls/{id}/actions`, `/devices`, `/panels`, `GET /api/openapi.json` (admin). |
| Critic R5 | Add `detect-private-key`, `check-added-large-files`, `check-toml` pre-commit hooks. |
| Critic R6 | UI strings: not in v1. |
| Fonts | **No vendored font.** Default stack `ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans", "Helvetica Neue", Arial, sans-serif`; numerals use `font-variant-numeric: tabular-nums`. Brands may add font files via `brand.font_files`. |
| Icons | One SVG sprite at `static/icons/sprite.svg`. Lucide path data is fine (ISC — keep `static/icons/LICENSE`), or hand-authored. |
| htmx | Vendored at `static/vendor/htmx-2.0.x.min.js` (admin pages only), fetched from the npm registry with its published integrity hash verified. |
| Python | `>=3.13` (`.python-version` 3.13). |

## 3. Waves and file ownership

Every agent reads `docs/architecture.md` and this file first. **Only edit files you own.** Never edit
`pyproject.toml` / `uv.lock` outside the Foundation wave — if you need a dependency, say so in your
report. Public signatures created by Foundation are contracts: you may add to them; if you must change
one, list it under "Contract changes" in your report.

### Wave 1 — Foundation (real implementations + stubs for everything else)

Real: `pyproject.toml`, `uv.lock`, ruff/pytest config, `.github/workflows/ci.yml`, `.pre-commit-config.yaml`,
`src/automation_server/{__init__,__main__,cli,settings,clock,services,app,lifespan}.py`,
`core/{model,state,mapping}.py`, `drivers/{base,registry}.py`, `drivers/common/{osc,coalesce,backoff}.py`,
`live/protocol.py`, `db/{engine,tables,migrations,repo,seed}.py`, `auth/secrets.py`,
`web/app.py` (router registration for every page module), `live/__init__.py` (registers
`live/panel_ws.py` and `live/admin_ws.py` routers), `api/__init__.py`,
`examples/{demo,sample-site}/{config.toml,seed.toml}`, unit tests for all of the above, and a
`/healthz` smoke test.

Stubs (signatures, docstrings, minimal bodies so the app boots against the `demo` instance): every other
module in the architecture §3 tree that a later wave owns.

### Wave 2 — parallel backend + design system

| Ticket | Owns |
|---|---|
| **A x32** | `drivers/x32.py`, `simulators/x32.py`, `tests/drivers/test_x32*.py` |
| **B qlcplus** | `drivers/qlcplus/**`, `simulators/qlcplus_ws.py`, `simulators/qlcplus_osc.py`, `tests/drivers/test_qlcplus*.py` |
| **C core** | `core/{controls,reconcile,validate}.py`, `drivers/{sim,manager}.py`, `live/hub.py`, `audit.py`, `tests/core/**` |
| **D auth** | `auth/{passwords,sessions,throttle,csrf,permissions,pin,elevation,panels,guards}.py`, `web/middleware.py`, `tests/auth/**`, `tests/test_hardening_contract.py` (remove each strict `xfail` as the behaviour lands) |
| **E design** | `static/css/{tokens,base,components}.css`, `static/js/{theme,slider}.js`, `static/icons/**`, `static/vendor/**`, `web/{brand,beforeware}.py`, `web/components/{layout,icons,toggles,toasts,forms,tables,slider}.py`, `web/pages/styleguide.py`, `tests/web/test_theme*.py`, `tests/web/test_brand*.py` |

### Wave 3 — surfaces + ops

| Ticket | Owns |
|---|---|
| **F1 kiosk** | `web/pages/{kiosk,pair,panel,advanced}.py`, `web/components/{controls,keypad}.py`, `static/css/panel.css`, `static/js/{live,panel,tiles,keypad,idle,guard}.js`, `live/panel_ws.py`, `tests/web/test_kiosk*.py`, `tests/web/test_panel*.py`, `tests/web/test_pair*.py`, `tests/js/kiosk*` — **plus** the readout minus-sign change in `core/mapping.py` (format functions only), `tests/fixtures/x32_db_vectors.json` and the formatter in `static/js/slider.js` |
| **F2a admin core** | `web/pages/{home,login,setup}.py`, `web/pages/admin/dashboard.py`, `web/pages/admin/__init__.py`, `live/admin_ws.py`, `api/routes/**`, `api/{deps,schemas}.py`, `static/js/admin.js`, `static/css/admin.css` **section F2a only**, `tests/web/test_login*.py`, `tests/web/test_setup*.py`, `tests/web/test_admin_dashboard*.py`, `tests/web/test_admin_ws*.py`, `tests/api/**` — **plus** the housekeeping change in `lifespan.py` (purge idle sessions via `auth.sessions.purge_expired()`) |
| **F2b admin config** | `web/pages/admin/{panels,controls,devices}.py`, `web/pages/admin/_config/**` (helpers), `static/js/admin-config.js`, `static/css/admin.css` **section F2b only**, `tests/web/test_admin_panels*.py`, `tests/web/test_admin_controls*.py`, `tests/web/test_admin_devices*.py` |
| **F2c admin system** | `web/pages/admin/{users,security,audit,settings,brand,system}.py`, `web/pages/admin/_system/**` (helpers), `static/js/admin-system.js`, `static/css/admin.css` **section F2c only**, `tests/web/test_admin_users*.py`, `tests/web/test_admin_security*.py`, `tests/web/test_admin_audit*.py`, `tests/web/test_admin_settings*.py`, `tests/web/test_admin_brand*.py`, `tests/web/test_admin_system*.py` |
| **G ops** | `deploy/**`, `docs/runbooks/**`, `docs/adr/**`, `CONTEXT.md`, `README.md`, `tests/test_white_label.py`, `tests/brand_denylist.txt`, `tests/test_guardrails.py`, `scripts/smoke.py` |

Shared admin helpers that more than one admin ticket needs belong to the design system
(`web/components/*`) and already exist; if one is missing, build it privately in your own helper
package and report it — the integrator promotes it.

### Wave 4 — whole-change review

Multi-lens review of the assembled v1 against `architecture.md` + this file → adversarial verification →
fixes → full test run → browser verification of every page in light/dark/system.

## 3a. UI design

The visual design is fixed in `docs/design/README.md` (kiosk = mockup A "Glass", admin = mockup B
"Console"). The shared custom slider (`static/js/slider.js` + `web/components/slider.py`) is owned by
ticket E and consumed by F1 (kiosk strips) and F2 (admin live controls).

## 4. Definition of done (every ticket)

- `uv run pytest` green for your tests **and** the full suite still green; `uv run ruff check` and
  `uv run ruff format --check` clean on your files.
- No org names in `src/` or `deploy/` (site packs live in their own repositories; `examples/` holds only
  neutral packs).
- No CDN or external URLs loaded at runtime; CSP-compatible (no inline `<script>` bodies, no `style=`
  attributes from FT components).
- Explicit FastHTML route paths with `name=`; no `from fasthtml.common import *` outside `web/`.
- A report: what you built, tests added, contract changes, anything unverified.
