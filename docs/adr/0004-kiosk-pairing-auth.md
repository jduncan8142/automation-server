# 0004. Kiosks are authorized by pairing (allowlist and open as alternatives)

- Status: accepted
- Date: 2026-10-18
- Sources: architecture §9.5, §9.6; implementation plan §1; `docs/research/security-kiosk-theming.md` §2

## Context

A panel URL (`/panel/<slug>`) is not a secret: anyone on the guest Wi-Fi could load it and change the
volume. Kiosks run unattended, have no keyboard, and must survive reboots without anyone typing a
password. Putting a token in the autostart URL leaks it into logs and history.

## Decision

- **Pairing (default).** An admin issues a one-time **6-digit code** for a panel (10 minutes, single use,
  only its SHA-256 hash stored; `PanelAuth` can key it with HMAC, which the app does not wire yet). It is typed on the kiosk's `/pair` keypad. The server mints a panel token
  and sets `as_panel=<token_id>.<secret>` (HttpOnly, SameSite=Strict, 400 days, re-issued on every panel
  page load; only the secret's hash is stored). Tokens are revocable one by one; revoking closes that
  kiosk's sockets with 4401.
- `POST /pair` is throttled per IP and globally; ten failures while a code is outstanding burn every
  outstanding code.
- **allowlist** (panel lists IPs/CIDRs) and **open** (no credential for the main page) remain per-panel
  alternatives for read-only kiosk filesystems and for demos.
- The kiosk autostart URL is `/kiosk`, which routes a credentialed device to its panel and anything
  else to `/pair`. No secret ever appears in a URL or in the kiosk's config file.
- The PIN-gated advanced page adds an **elevation bound to one panel and one browser** (`as_elev`), on
  top of the panel credential.

## Consequences

- Kiosks need a persistent Chromium profile (`--user-data-dir`, never `--incognito`) and Overlay FS off
  or a writable profile location; otherwise they return to `/pair` after every reboot.
- A stolen or replaced kiosk is handled by revoking its token in Admin → Panels. A shell on a kiosk (or
  DevTools in its browser) exposes that panel's cookie, and whatever the kiosk's network can reach:
  pairing does nothing for the unauthenticated X32 and QLC+ ports, so kiosks need their own VLAN that
  reaches only the server, and a managed Chromium policy without DevTools (`docs/runbooks/kiosk-setup.md`
  §4).
- Pairing a kiosk needs an admin with a laptop or the CLI (`automation-server panel pair-code <slug>`).
- Panels are devices, not users: they never get admin permissions.
