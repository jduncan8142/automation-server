# 0003. QLC+ over two transports: OSC commands, WebSocket read-back

- Status: accepted (amended 2026-12-13, see [Amendments](#amendments))
- Date: 2026-10-18
- Sources: architecture §5.4, §16 decision 1; implementation plan §1; `docs/research/qlcplus.md` §2–§5

## Context

The owner asked for QLC+ "over OSC". QLC+'s OSC input is one-way: no acknowledgement, no state, no
health, and a re-pressed Toggle button turns its look off. The QLC+ web API (WebSocket) gives function
status pushes, discovery and health, but its embedded web server has been reported to stop
answering on its own (UNVERIFIED: no public source), and show files that a
show controller can also drive are built around OSC-bound Virtual Console buttons (the
`/show/look/<slug>` path convention).

## Decision

- Ship **both** drivers: `qlcplus.osc` (commands: a 1.0 → 0.0 pulse to Toggle buttons in one Solo Frame;
  a float for the Grand Master) and `qlcplus.ws` (function status, discovery, health, optional commands).
- The recommended (and first-site) configuration uses **OSC for commands and WebSocket for read-back**,
  through binding roles: each option has an OSC `command` binding and a WS `feedback` binding on
  `function:<name>`.
- The OSC device may borrow the WS device's health (`health_from`), capped at *degraded*, so commands
  keep flowing when only the web server is down.
- Never re-send a scene option that is already active or pending (protects Toggle buttons); `force_select`
  ("Re-send") exists for recovering from wrong assumed state. *(Amended 2026-12-13: this applies to
  toggle transports; see [Amendments](#amendments).)*
- The Grand Master value is re-asserted when the WS device comes back online (`reassert_on`), and
  remembered across server restarts.

## Consequences

- Panels show *confirmed* lighting state, including looks started at the desk, while the show file keeps
  the OSC look-path convention.
- If the web API is unreliable on a site, disabling the WS device degrades to OSC-only: state becomes
  *assumed* and desk-side changes are not seen; the UI says so.
- Two device rows per QLC+ host, and a show-file checklist ([qlcplus-setup.md](../runbooks/qlcplus-setup.md)).
- Several behaviours (Toggle pulses, GM over OSC, pushes for VC-started functions) must be confirmed
  on the real show file ([hardware-acceptance.md](../runbooks/hardware-acceptance.md)).

## Amendments

### 2026-12-13: "never re-send an active option" is for toggle transports (issue #13)

- The rule above protects **toggle transports**: drivers whose `idempotent_recall` is False, such as
  `qlcplus.osc`, where a second pulse to a Toggle button turns the look off. For them it still holds in
  full, and the server now also refuses to pulse a look the feedback reports running while another one
  is shown (a mixed stage: "That look is already on").
- Drivers that set `idempotent_recall` (`qlcplus.ws`: starting a running function is a no-op and the
  recall re-sends the stops; the `sim` driver) **may re-apply** the shown look: a select of the active
  option is sent again, and Re-send is allowed while it is confirmed, which clears a drifted or mixed
  stage (issue #13).
- The **server-side guard is authoritative**: `ControlService` decides per option from the drivers of its
  command bindings, whatever a panel's tiles do. See [architecture §7.3](../architecture.md#73-command-path-optimistic-ui-and-reconciliation).
