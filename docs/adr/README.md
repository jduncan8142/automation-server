# Architecture decision records

Short records of decisions that shape the code, in [MADR](https://adr.github.io/madr/) style (context,
decision, consequences). The full design is [`../architecture.md`](../architecture.md); where it and
[`../implementation-plan.md`](../implementation-plan.md) disagree, the implementation plan wins.

| # | Decision | Status |
|---|---|---|
| [0001](0001-fastapi-outer-fasthtml-mounted.md) | FastAPI is the outer app; FastHTML is mounted at "/" | accepted |
| [0002](0002-controls-bindings-drivers.md) | Controls → Bindings → Drivers (a controller swap is a binding edit) | accepted |
| [0003](0003-qlcplus-dual-transport.md) | QLC+ over two transports: OSC commands, WebSocket read-back | accepted (amended 2026-12-13) |
| [0004](0004-kiosk-pairing-auth.md) | Kiosks are authorized by pairing (allowlist and open as alternatives) | accepted |
| [0005](0005-kiosk-theme-stored-server-side.md) | The kiosk theme is stored server-side, per panel | accepted |
| [0006](0006-relative-drag-slider-and-cap.md) | A custom relative-drag slider, and "never raise above the cap" | accepted |
| [0007](0007-sqlite-and-seed-toml.md) | SQLite for site data, seeded from TOML; config.toml for the instance | accepted |

New record: copy the shape of an existing one, take the next number, and add it to this table. A
superseded record stays, with its status changed to "superseded by NNNN". A change that narrows or
clarifies a decision without replacing it is an **amendment**: a dated `### YYYY-MM-DD: …` entry under an
`## Amendments` heading at the end of the record, a pointer next to the decision it changes, and
"(amended YYYY-MM-DD)" after the status here and in the record.
