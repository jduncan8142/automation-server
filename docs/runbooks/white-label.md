# Onboard a new organisation (white-label)

The code is brand-neutral. Everything that belongs to an organisation (name, colours, logos, devices,
controls, panels) lives in its **instance data directory**, created from an **instance pack**. A new
organisation needs no code change (architecture §10).

## What an instance pack contains

```
examples/<site>/
├── config.toml        # server bind/hosts, [brand], [security], [seed]
├── seed.toml          # devices, controls (with options and bindings), panels (with placements)
└── brand/             # logo.svg, logo-dark.svg, favicon.svg, fonts/*.woff2
    └── README.md      # what files the org supplies (not copied)
```

`examples/demo` is the neutral starting point (simulated devices). `examples/sample-site` is a fictional
site: a worked example of QLC+ (OSC commands + web read-back) and an X32, with
RFC 5737 documentation addresses (192.0.2.0/24) in place of a real network.

## 1. Start from the demo

On a development machine:

```bash
cp -r examples/demo examples/<site>        # or keep the pack outside this repository
uv run automation-server --data-dir ./instance-<site> init --from examples/<site>
uv run automation-server --data-dir ./instance-<site> serve      # http://127.0.0.1:8000
```

`instance-*/` is git-ignored: the data directory holds copies of the pack plus the database and
secrets, none of which belong in a commit (the pack itself does).

A real site's pack holds its network layout and branding, so keep it in the organisation's own
(usually private) repository, not in this one; `init --from` and `install.sh --pack` take any directory
path. Never put org-specific files in `src/` or `deploy/`: the white-label test fails on org names
there. The commands below use `examples/<site>` for brevity; substitute the pack's path.

## 2. Brand (`config.toml` → `[brand]`)

```toml
[brand]
org_name = "Example Community Centre"   # admin sidebar, Admin → Brand, the kiosk logo's alt text
product_name = "Room Control"           # <title>, header, web manifest (max 60 characters)
short_name = "Room"                     # tight spaces, manifest short_name (max 24)
accent = "#2f6feb"                      # one brand colour, #rrggbb
# accent_dark = "#7aa7ff"               # optional lighter variant for dark mode
# logo = "brand/logo.svg"               # files under brand/ only
# logo_dark = "brand/logo-dark.svg"
# favicon = "brand/favicon.svg"
# font_family = "Brand Sans"            # letters, digits, spaces, _ and - only
# font_files = ["brand/fonts/BrandSans.woff2"]
support_text = "Need help? Ask the AV team."   # kiosk footer
```

- Values are validated, never pasted raw into CSS: a bad colour or font name stops startup with a
  clear error.
- Text on accent fills is picked black or white for contrast automatically. Admin → Brand previews the
  brand in both themes and warns when the accent's contrast is below 4.5:1.
- Fonts are self-hosted from `brand/fonts/`; nothing is loaded from Google Fonts or a CDN.
- Default (no `[brand]`): "Control Panel", a neutral blue accent, the system font stack.

## 3. Logos and icons (`brand/`)

| File | Use | Notes |
|---|---|---|
| `logo.svg` | header on light backgrounds | SVG preferred; a square mark or a wordmark up to 4:1, legible at 32 px tall |
| `logo-dark.svg` | header on dark backgrounds (kiosks default to dark) | optional, falls back to `logo.svg` |
| `favicon.svg` | browser tab, web manifest icon | square |
| `fonts/*.woff2` | brand font | list in `font_files` |

Header logos are sized by **height**: 32 px tall in the admin sidebar and the sign-in/pairing
headers, 44 px tall on kiosk headers (40 px on short screens). Width follows the logo's shape up to
4× its height (2.5× in the admin sidebar); a wider logo is scaled down to fit that box, and on a
crowded kiosk header a wide logo narrows before the panel name does. The product name is always shown
as text beside the logo, so a logo need not repeat it. Admin → Brand previews both logos in the kiosk
header's box. Without a logo, a generic square mark on the accent colour is used.

Only image and font files are served from `/brand/` (`.svg .png .ico .webp .jpg .woff2 .woff`).
`init --from` copies them (never symlinks or READMEs). Restart after changing `config.toml`.

## 4. Devices, controls and panels (`seed.toml`)

The seed is imported once into an empty database; afterwards the **database is the source of truth**
and the admin console edits it. Keep the seed in git as documentation and as a rebuild path.

1. **Devices**: one table per device. Kinds: `x32.osc`, `qlcplus.osc`, `qlcplus.ws`, `sim`. Put
   passwords in `secrets/` and reference them (`secret = "file:<name>"`), never inline.
   See [x32-setup.md](x32-setup.md) and [qlcplus-setup.md](qlcplus-setup.md).
2. **Controls** have stable dotted ids (`room.volume`) that never name a device: `scene_group` (lighting
   looks, with `[[controls.options]]`), `level` (faders; `display = "x32_db"` or `"percent"`), `mute`.
3. **Bindings** connect a control (or option) to a device address with a `role`: `both` (default),
   `command` (send only, e.g. QLC+ OSC pulses) or `feedback` (read only, e.g. QLC+ `function:<name>`).
4. **Panels**: one per wall location (`slug` is the URL `/panel/<slug>`), `theme` (dark by default),
   `main` placements for everyone and `advanced` placements behind the PIN, each with an optional
   `max_level` cap (0.75 = 0 dB on an X32 fader) and a paired `mute`. A `scene_group` placement can
   show only some looks: `options = ["full", "off"]` (omit it for all looks; an empty list shows
   none, "Needs setup"). Place the control in both sections to offer a few looks on `main` and all
   of them behind the PIN; do not split the looks across two scene groups (each would only stop its
   own looks).

Validate before importing, and import into a fresh data directory or replace an existing site. On a
development machine (`uv run automation-server --data-dir ./instance-<site> ...`) relative paths work.
On an installed server the CLI wrapper runs as the service user from `/`, so first put the seed where
that user can read it, then point the commands at that file:

```bash
sudo install -o automation -m 0600 ~/automation-server/examples/<site>/seed.toml /var/lib/automation-server/seed-new.toml
automation-server check --seed /var/lib/automation-server/seed-new.toml
automation-server seed import --replace /var/lib/automation-server/seed-new.toml   # replaces devices/controls/panels
sudo systemctl restart automation-server        # a running server does not see a CLI import until restarted
automation-server seed export > site-seed.toml  # DB back to TOML after admin edits (stdout: any path works)
```

This works for any seed file, committed or not. A pack that is **committed** (and was in the checkout
when `install.sh` last ran) is also installed with the code, so
`/opt/automation-server/examples/<site>/seed.toml` can be used directly; `install.sh` copies tracked
files only, so an uncommitted pack is never there.

## 5. Install on the site

```bash
cd ~/automation-server                     # the checkout
sudo deploy/install.sh --pack examples/<site>
sudo deploy/install.sh --pack ~/site-pack  # or the site's own pack repository, cloned next to it
```

An uncommitted pack is enough to create the data directory, but only tracked files are copied to
`/opt/automation-server`: commit the pack (then run the installer again) to have it on the box for later
re-checks and re-imports, or use the `seed-new.toml` route in step 4.

Then follow [install-server.md](install-server.md) (first admin, PIN, `allowed_hosts`) and
[kiosk-setup.md](kiosk-setup.md) for each wall panel. Fill in
[hardware-acceptance.md](hardware-acceptance.md) before go-live.

## 6. Guardrails to keep the code neutral

- `tests/test_white_label.py` scans `src/` and `deploy/` for every term in `tests/brand_denylist.txt`
  (organisation names, product names, codenames, brand colours, network prefixes). The list stores
  SHA-256 digests of the normalised terms. **A digest is not a secret**: it keeps a term from being
  read by accident, but anyone who guesses the term can confirm it with one hash, and short names,
  initials and address prefixes are easy to guess. So:
  - An organisation that may be named publicly: **add digests of its names and accent colour** to
    `tests/brand_denylist.txt` in the same change (the comment at the top of the file has the one-line
    command that prints a digest). A site pack under `examples/` is checked too: its `[brand]` names
    and accent must be covered.
  - An organisation that must not be named in this repository, or whose network layout is private:
    put its terms (plain text is fine there: names, product names, initials, accent colours, address
    prefixes such as `10.1.2`) in a file in **its own private site repository**, one per line, and have
    that repository's CI check out this one and run
    `BRAND_DENYLIST_EXTRA=/path/to/site-denylist.txt uv run pytest tests/test_white_label.py`.
    Several files can be given, separated by `:`; a missing file fails the run.
- Neutral identifiers stay as they are for every org: package `automation_server`, CLI
  `automation-server`, env prefix `AUTOMATION_`, cookie prefix `as_`, unit `automation-server.service`,
  kiosk launcher `panel-kiosk`.
- A custom device type for one organisation is an installable package that registers a driver under
  the `automation_server.drivers` entry-point group, not a fork.
