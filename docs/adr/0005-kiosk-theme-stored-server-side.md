# 0005. The kiosk theme is stored server-side, per panel

- Status: accepted
- Date: 2026-10-18
- Sources: architecture §10.2; `docs/research/security-kiosk-theming.md` §4

## Context

Pages support light, dark and system themes without a flash of the wrong theme and without an inline
pre-paint script (the CSP is `script-src 'self'`). The research sketch kept every theme choice in a
cookie. For wall panels that fails in three ways: a year-long cookie silently overrides the admin's
per-panel default; a kiosk with a read-only or Overlay-FS profile loses the cookie at every reboot; and
an admin laptop opening a panel page would show the admin's preference instead of the panel's look.

## Decision

- **Kiosk pages** (`/panel/{slug}`, `/panel/{slug}/advanced`) render the panel's stored theme
  (`panels.theme` in the database; **dark** by default and in the seeds). It is changed from the
  advanced page (behind the PIN) or Admin → Panels, audited, and pushed live to that panel's sockets
  (`{"type":"theme"}`).
- **Every other page** (`/`, `/login`, `/setup`, `/pair`, `/kiosk`, `/admin/...`) follows the
  `as_theme_app` cookie, defaulting to **system**.
- The server writes `data-theme` on `<html>` and a matching `<meta name="color-scheme">` first in
  `<head>`; tokens use `light-dark()`. `theme.js` only handles toggles.

## Consequences

- No flash and no inline script; the theme is right on first paint for both surfaces.
- An admin's preference never leaks onto a panel page in the same browser (kiosk paths ignore the app
  cookie), and a panel's theme survives kiosk profile resets.
- The public main page has no theme toggle; changing a wall panel's theme needs the PIN or an admin.
- `/pair` follows the OS setting reported by Chromium under labwc, which is **UNVERIFIED** (it only
  affects the one-time pairing screen).
