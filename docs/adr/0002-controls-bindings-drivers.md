# 0002. Controls → Bindings → Drivers

- Status: accepted
- Date: 2026-10-18
- Sources: architecture §5, §6

## Context

The first site drives QLC+ and a Behringer X32 directly. A show controller may later front both, and
other organisations will bring other consoles.
Panels and the admin UI must not care which device or protocol sits behind a button.

## Decision

- **Controls** are what panels place and users operate: `scene_group` (one active option), `level`
  (0..1) and `mute` (true = muted). They have stable dotted ids (`room.volume`) and never name a host,
  address or driver.
- **Bindings** attach a control (or a scene option) to a device address with a role: `both`, `command`
  (send only) or `feedback` (read only), plus `min`/`max` calibration. Several bindings fan out; the
  first `both`/`feedback` binding is the authoritative state source.
- **Drivers** implement one `Driver` protocol (recall, set level, set mute, read, discover, health),
  with normalized values (levels 0..1, mute true = muted). Built-ins: `x32.osc`, `qlcplus.osc`,
  `qlcplus.ws`, `sim`; more load from the `automation_server.drivers` entry-point group.
- Caps are policy on the placement (`max_level`) and control (`hard_max`), never in bindings.

## Consequences

- **Swapping to a show controller is a binding edit**: the same control ids, panels and pages, with
  bindings pointing at a show-controller device (the reserved `show.conductor` kind) once such a
  controller offers a control API. The QLC+ OSC look paths already follow the `/show/look/<slug>`
  convention, so a show controller can fire the same VC buttons.
- A white-label site with another console adds a driver package, not a fork.
- Validation can check every binding against the driver's capabilities and address allowlist before
  anything is sent; a broken binding disables one control ("Needs setup"), never the server.
- The core (`core/`, `drivers/`) imports nothing from the web layers.
