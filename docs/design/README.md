# UI design direction (v1)

Three directions were mocked up as self-contained pages (`mockups/`) and compared at 1280×800 and
1024×600. **Decision: a hybrid.** Kiosk surfaces follow **A — Glass**; admin pages follow
**B — Console**; a few details are borrowed from **C — Tonal**. The mockups are *reference*, not code
to copy: they hard-code a fictional organisation's name and demo data, and use inline scripts and
styles that the real app's CSP forbids. The screenshots are those mockups at a 1280×800 viewport
(device scale 1), taken with Playwright from `mockups/<file>.html#<screen>-<theme>` (for example
`a-glass.html#panel-dark`).

| Surface | Reference | Screenshot |
|---|---|---|
| Kiosk main panel (`/panel/{slug}`) | `mockups/a-glass.html#panel-dark` | `shots/kiosk-panel-dark.png`, `shots/kiosk-panel-light.png` |
| Kiosk advanced (`/panel/{slug}/advanced`) | `mockups/a-glass.html#advanced-dark` | `shots/kiosk-advanced-dark.png` |
| PIN sheet | `mockups/a-glass.html#pin-dark` | `shots/kiosk-pin-dark.png` |
| Admin (all `/admin/*`, `/login`, `/setup`, `/pair`, `/kiosk`) | `mockups/b-console.html#admin-light` | `shots/admin-light.png`, `shots/admin-dark.png` |

## Kiosk (A — Glass)

- Deep graphite background (`#0B0D12 → #10131C`) with a faint accent-tinted gradient; surfaces are
  layered with hairline borders, a 1px inset top highlight and a soft long shadow. Light mode:
  `#ECEEF2` background, white surfaces.
- **Translucency is an enhancement, not a dependency.** `backdrop-filter` only inside
  `@supports (backdrop-filter: blur(1px))` and never when `<html data-effects="reduced">` (a per-panel
  setting for slow SBCs). Every surface must read correctly without blur.
- Scene tiles: 24px radius, icon bubble top-left, label bottom-left (30px), state line under it.
  Active = accent gradient fill + soft two-layer accent glow + white check badge + "Active" text.
  Pending = pulsing outline + "Sending…". Off = "Press and hold" + 800ms ring/sweep.
- Volume card: label + target caption ("Main stereo") + **"Max 0 dB" lock chip** (from C) in the card
  header; 60px tabular readout; capsule fader with dB scale on the left (+10, cap, −10, −20, −30,
  −60), a hatched lock zone above the cap with a lock glyph, and a pill thumb with grip lines;
  full-width Mute below (MUTED = danger fill + crossed speaker + text; track dims).
- Header: logo tile, panel name, status chips (dot/shape + word, never colour alone; on narrow or
  crowded headers healthy chips drop "Online" first; problem chips keep their word up to 3 groups,
  2 on Advanced), clock, gear.
  Footer: support text left, **connection status right** ("Connected", from B).
- Advanced: same header with `· Advanced`, **countdown chip** ("Returns in 1:42"), white Exit button
  in the gear's position; segmented tabs Lights / Sound / Panel; channel strips with icon, name,
  target caption, readout, "Assumed" marker, fader, paired mute. Device warnings ("No live updates ·
  polling every 2 s", from B) sit at the right of the tab bar.
- PIN sheet: centred sheet over a dimmed, blurred (when supported) backdrop; 6 dots; 3×4 round keys
  ≥ 76px; Cancel.

## Admin (B — Console)

- Left sidebar (product name + org name, groups Operate / Access / Configure, counts and warning
  badges, footer with version/uptime); collapses to a top bar under 900px.
- Top bar: breadcrumb, LIVE pill, icon theme toggle (Light / System / Dark), user menu.
- Page header: title + one-line summary, primary actions on the right (e.g. "Run validation",
  "Pair a kiosk").
- Dashboard: device health cards (driver kind + address in mono, status badge, recent-health bar,
  one-line detail), Integrity card, Connected panels table, Live controls (segmented scene picker,
  horizontal sliders with cap tick and readout, Mute buttons, Re-send), Recent activity with
  action-code chips (`control_command`, `pin_ok`, `pin_fail`…).
- Density: 13–15px body, 32–44px targets (desktop), 12/9/7px radii, 1px borders, cards get a 1–2px
  shadow in light mode only.

## Shared tokens

- All colours are `light-dark()` tokens on `:root`; `<html data-theme="light|dark|system">` sets
  `color-scheme`. One brand input `--brand-accent` (neutral default `#2F6FEB`); accent text, soft,
  glow, line and focus variants are derived with `color-mix()`; text-on-accent picked for contrast.
- Status: ok `#0D7F55`/`#3DD68C`, warn `#A85507`/`#F5B544`, danger `#C92A36`/`#FF6B6E`
  (mute fill and danger buttons `#D42F3C`/`#D63842`, white text at 4.5:1 or better in both themes).
- System font stack, tabular numerals for every readout/clock/IP, real minus sign (−).
- Motion 120/150/180ms, press `scale(.97)`; everything except feedback (hold ring) collapses under
  `prefers-reduced-motion`.
- Icons: Lucide-derived SVG sprite (ISC).
