# 0006. A custom relative-drag slider, and "never raise above the cap"

- Status: accepted
- Date: 2026-10-18
- Sources: architecture §6.5, §7.4, §11.1; implementation plan §2 (critic C5, critic R1)

## Context

A native `<input type=range>` jumps to wherever the finger lands: one tap on the track can send a gym's
volume from −30 dB straight to the cap. Volume on a public panel is capped (0 dB on the main page,
+5 dB behind the PIN), but an engineer at the desk may legitimately run it hotter, and a public touch
must not undo that by slamming it back to the panel cap — nor push it higher.

## Decision

- **Slider:** a custom `role="slider"` element (`static/js/slider.js`, `web/components/slider.py`) with
  pointer capture and **relative drag**: the value moves by how far the finger travels from wherever it
  lands, and a tap never jumps the value. Keyboard arrows, PageUp/PageDown, Home/End and
  `aria-valuenow/min/max/valuetext` are supported. Vertical in strips, horizontal allowed. Sends are
  throttled (≤ 50 ms, trailing and final values always sent); server updates are ignored while dragging
  and for 400 ms after release.
- **Cap semantics, "never raise above cap":** for a capped actor,
  `applied = min(value, max(cap, current))`, where `current` is the control's current known value (or
  the cap when unknown). Over-cap requests are clamped server-side, not rejected; the ack carries the
  applied value and the slider snaps to it. `hard_max` caps everyone, admins included.

## Consequences

- No accidental jumps; the readout and the cap tick tell the user why the thumb stops.
- A public user can lower an engineer's +5 dB but never raise above `max(cap, current)`; once lowered
  below the cap, the cap applies again.
- More code than a native input (pointer, keyboard and accessibility handling) and a JS test suite
  (`tests/js/slider.test.mjs`); slider feel on the real Pi is a hardware-acceptance item.
- A maximum rise rate (`max_rise_per_s`) is deferred to v1.1.
