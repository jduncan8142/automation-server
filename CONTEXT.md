# Context: the domain language

The words this project uses, what they mean here, and where they live in the code. Use them the same
way in code, UI text, docs and conversations. Design detail: [`docs/architecture.md`](docs/architecture.md);
decisions: [`docs/adr/`](docs/adr/README.md).

## Surfaces

**Panel**
: One wall location's control surface, e.g. "Main Room". A database row with a `slug` (its URL,
  `/panel/<slug>`), a name, a stored **theme**, an **auth mode** and two **sections** of **placements**.
  Several kiosks may show the same panel; each has its own credential and its own elevation.
  Code: `core/model.py` (`Panel`), `web/pages/panel.py`.

**Kiosk**
: The physical device showing a panel: an SBC (typically a Raspberry Pi) with a touch display running
  Chromium full-screen from `deploy/kiosk/panel-kiosk.sh`. It opens `/kiosk`, which routes it to its
  panel or to `/pair`. A kiosk is a device, never a user.

**Section**
: The part of a panel a placement belongs to: `main` (the public page, no PIN) or `advanced` (the same
  panel's extra controls, behind the PIN at `/panel/<slug>/advanced`).

**Placement**
: A control put on a panel section, with a position, an optional `max_level` **cap**, an optional paired
  `mute` control, an optional label override and, for a `scene_group`, an optional **look filter**. The
  same control can be placed on several panels and in both sections with different caps and filters,
  e.g. 4 everyday looks on `main` and all 12 on `advanced`. Never split one set of looks across two
  scene groups instead. Code: `core/model.py` (`Placement`).

**Look filter**
: The looks of a `scene_group` one placement shows and lets panel actors select (unset = all). Panels
  cannot select a look their placement hides and never see its label or key (a live hidden look is
  "another look"), but choosing a shown look still stops a hidden one. A filter none of whose looks
  exists any more (or an empty one) **fails closed**: that section shows "Needs setup" for the control
  and no look. Code names: stored as the placement's `options` (seed key and DB column, a list of option
  keys); at runtime a `LookFilter` (`Placement.option_filter`; `shows_all`, `allows(key)`,
  `fails_closed`), with `Placement.shown_options` (the options it renders), `Placement.needs_looks`
  (fails closed), `ControlService.viewer_options` (a panel viewer's filter) and the layout editor's
  ticked `row.looks`.

**Admin console**
: The signed-in pages under `/admin` (dashboard, panels, controls, devices, users, security, audit,
  settings, brand, system), for **users** with permissions; never shown on kiosks.

## Control model

**Control**
: Something people operate, with a stable dotted id such as `room.volume`. Kinds: `scene_group` (pick
  one **option**), `level` (a 0..1 fader, shown in dB or percent) and `mute` (`true` = muted). A
  control never names a host, address or protocol. Code: `core/model.py`, `core/controls.py`.

**Option**
: One choice of a `scene_group` control, e.g. a lighting look "Full". It has a key, label, icon,
  `confirm` (`none`, or `hold` for an 800 ms press-and-hold) and its own **bindings**.

**Binding**
: The link from a control (or option) to a **device** address, with a **role** and `min`/`max`
  calibration. Several bindings fan out; the first `both`/`feedback` binding is the authoritative
  state source. Changing what hardware does the work (e.g. handing it to a show controller) is a binding
  edit; controls and panels stay the same.

**Role** (of a binding)
: `both` (send commands here and read state from here; the default), `command` (send only, e.g. QLC+ OSC
  pulses) or `feedback` (read only, e.g. QLC+ `function:<name>` over the web API).
  Not to be confused with a user's role (`admin`, `operator`).

**Cap**
: The highest level an actor may set: a placement's `max_level` for panels, the control's `hard_max`
  for everyone. Over-cap requests are clamped, not rejected, and a capped actor never raises a level
  above `max(cap, current)` ("never raise above cap").

**Device**
: A configured piece of equipment the server talks to: an X32 console, a QLC+ host (one device per
  transport), a simulated device. A database row with an id, a **driver** kind, connection config and an
  optional secret reference (`file:<name>` under `secrets/`).

**Driver**
: The code that speaks one device protocol behind the common `Driver` interface: `x32.osc`,
  `qlcplus.osc`, `qlcplus.ws`, `shelly.rpc` (Shelly plugs and relays, on/off), `sim`. Drivers normalize values (levels 0..1, mute true = muted), own
  their reconnects, and accept only allowlisted addresses. Others plug in through the
  `automation_server.drivers` entry-point group. Code: `drivers/`.

**Health**
: A device's connection state: `online`, `degraded` (working with a limitation, e.g. "no live updates"),
  `offline`, `unknown` (nothing to probe yet; does not disable controls), `disabled`, `error`
  (misconfigured, e.g. bad credentials). Shown as status chips on panels and cards in the admin.

**Schedule**
: A timed command: select one **option** of a `scene_group` (a look, a plug's On/Off) or set a `mute`,
  **once** on a date or **weekly** on chosen days (optionally between two dates), at a wall-clock time
  in the server's time zone. Runs as the system actor `schedule:<id>`; a run noticed more than 5 minutes
  late is "missed", not run. Not to be confused with the reserved panel `sleep`/`wake` messages.
  Code: `core/schedules.py` (`Schedule`, `Scheduler`), `web/pages/admin/schedules.py`.

## State

**Confirmed / Assumed / Pending** (control state status)
: *Pending*: a command was sent and the device has not answered yet. *Confirmed*: the value was reported
  by a device (push, reply, poll or a feedback binding). *Assumed*: sent over a one-way path that cannot
  confirm (e.g. QLC+ OSC without read-back). Also *unknown* (no information yet) and *error* (failed or
  not confirmed in time). A scene group is *confirmed* only when its look reports active **and no other
  look does**; otherwise it is *error* with a plain message ("Previous look still running: Full", "Several
  looks running: …", "Look applied, but these could not be stopped: …") until the others stop; its tile
  stays active with a warning. That message is a **look note**: kept structured (which looks), so each
  panel gets it worded for the looks it shows (`core/looks.py`). The UI never shows state by colour
  alone. Code: `core/state.py`, `core/reconcile.py`.

**Suspect** (look)
: A look of a scene group that a recall could not prove stopped: the driver could not stop it, or the
  recall never reached the device that would have. While suspects remain, the new look is not
  *confirmed* ("Look applied, but these could not be stopped: …"); a look stops being a suspect when it
  reports inactive or the next recall stops it. Code: `SceneTracker.suspects` (`core/reconcile.py`).

**Owed stops**
: Stops a QLC+ web-API recall could not send because the connection dropped after it started the new
  look. The driver remembers them and sends them right after the next connect, but only if the target
  look is still running and the QLC+ function list is unchanged; a newer recall covering those looks,
  or a reload that unbinds them, drops them. Code: `_Owed` in `drivers/qlcplus/ws.py`.

**Sent, not acknowledged**
: A scene recall that went out but got no answer within the send timeout. The command fails, but the
  state says "Sent, not acknowledged" (never silently unchanged) while the recall may still land, and the
  feedback is read back. If it lands after all, the look is recorded as if just sent and audited
  ("Applied after a timeout"). With several bindings, one that timed out next to one that was delivered
  is "Not acknowledged by <device>", not "Not sent to <device>". Code: `ControlService._late_recall`.

**Settle window** (`settle_s`)
: A scene group's allowance for crossfades, about its longest fade-out between looks (default 3 s). Looks
  that still run side by side within it after a look change are not an error: a select stays *pending*,
  a desk change shows the newest look *assumed*. Only a mix that outlives it becomes the *error*.

**Re-send** (`force_select`)
: Sending a control's value again even though the server thinks it is already in effect; used when an
  assumed state is wrong. Available on the advanced page and the admin dashboard. Refused for a look the
  device reports running (a second QLC+ Toggle pulse would turn it off), unless the look can be
  re-applied.

**Re-apply**
: Selecting the look that is already shown, to send it again: it starts the look (harmless) and stops
  every other look of the group, clearing a drifted or mixed stage. Only where every command driver of
  that look sets `idempotent_recall` (QLC+ over the web API, the `sim` driver); never on QLC+ OSC Toggle
  buttons. Panels then let a tap on the active tile send instead of only nudging it.

**Re-assert** (`reassert_on`)
: Re-sending a control's last commanded value when a named device comes back online (e.g. QLC+ resets
  its Grand Master on project load). The value survives server restarts.

**Snapshot**
: The full state, health and elevation a socket receives after `hello`, on every reconnect and after a
  queue overflow. Part of the **live protocol** (JSON over WebSocket, `live/protocol.py`).

## Access

**User**
: A person with a username, password and a role (`admin` or `operator`) who signs in to the admin
  console. Created with `automation-server user create` (there is no default account).

**Pairing**
: How a kiosk becomes trusted for one panel: an admin issues a one-time 6-digit code, it is typed on the
  kiosk's `/pair` keypad, and the kiosk receives a long-lived, revocable `as_panel` cookie. The default
  **auth mode**; the alternatives are `allowlist` (by kiosk IP) and `open` (no credential, demos only).

**Holder**
: Who holds a panel credential, for throttles and elevation binding: the kiosk's token
  (`token:<id>`) in pairing mode, the client IP (`ip:<addr>`) otherwise.

**PIN**
: The site-wide numeric code (6 digits by default) that opens a panel's advanced section. Stored
  peppered and hashed; attempts are throttled per holder and site-wide.

**Elevation**
: The short-lived permission, after a correct PIN, to use a panel's advanced section. Bound to one panel
  **and one browser** (the `as_elev` cookie and its holder), ended by Exit, 2 minutes idle or 15 minutes
  absolute. Kept in memory: a server restart ends all elevations.

**Actor**
: Who issues a command, built per command: a panel (elevated or not), a user, the API or the system.
  Decides which controls may be operated and which cap applies.

## Instances

**Instance / data directory**
: One organisation's deployment: a directory (`/var/lib/automation-server` under systemd,
  `./instance` in development; `--data-dir` / `AUTOMATION_DATA_DIR`) holding `config.toml`,
  `seed.toml`, `app.db`, `backups/`, `brand/` and `secrets/`. The code never contains instance data.

**Instance pack / brand pack**
: The files an instance is created from with `automation-server init --from <pack>`: `config.toml`
  (including `[brand]`: names, accent colour, logo and font files), `seed.toml` and `brand/`.
  `examples/demo` is neutral; `examples/sample-site` is a fictional worked example. Real
  sites keep their packs in their own private repositories and pass the path to `--from`/`--pack`.

**Seed**
: A TOML description of devices, controls, options, bindings and panels, imported once into an empty
  database (or with `seed import --replace`). Afterwards the database is the source of truth;
  `seed export` writes it back to TOML.

**Simulator**
: A protocol-level fake of real equipment (`automation-server simulate x32|qlcplus-ws|qlcplus-osc`)
  used to exercise the real drivers without hardware. Distinct from the `sim` **driver**, an in-process
  simulated device used by the demo instance.

**White-label**
: Reusing the system for another organisation with a different instance pack and no code change.
  Guarded by `tests/test_white_label.py`: `tests/brand_denylist.txt` holds SHA-256 digests of terms
  that may be public, and a private site repository adds its own terms through `BRAND_DENYLIST_EXTRA`
  (a digest stops casual reading, not someone confirming a guess).
