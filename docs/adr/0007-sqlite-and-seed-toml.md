# 0007. SQLite for site data, seeded from TOML; config.toml for the instance

- Status: accepted
- Date: 2026-10-18
- Sources: architecture §8; `docs/research/fasthtml-fastapi.md` §11

## Context

A site needs durable users, sessions, devices, controls, panels, settings and an audit log on a single
small box, edited live from the admin console. Integrators also need to describe a site as reviewable
text, reuse it for another organisation and rebuild it after a lost SD card. Live device state must
never be trusted from disk.

## Decision

- **`config.toml`** in the data directory (plus `AUTOMATION_*` environment overrides) holds instance
  settings that need a restart: bind address, allowed hosts, HTTPS flag, brand, security policy, seed
  path. A malformed file stops startup (bad *config* fails).
- **SQLite** (`app.db`, WAL, foreign keys on; SQLModel tables; only `db/repo.py` issues queries) holds
  everything edited live. Schema versions use `PRAGMA user_version`; every migration takes an online
  backup first, and a database newer than the code refuses to start. A nightly backup is taken too;
  the 14 newest backups of either kind are kept.
- **Seed TOML** (`seed.toml`) describes devices, controls, options, bindings and panels. It is imported
  once into an empty database (or with `seed import --replace`), validated with the same models and
  validator as the admin UI; afterwards the **database is the source of truth**. `seed export` writes
  it back to TOML for git.
- **`secrets/`** (0700, files 0600) holds the session key, PIN pepper and device passwords; secret values
  never enter the database. Live device state is in memory only (except the last commanded value of
  `reassert_on` controls).

## Consequences

- No database server to run; backups are single files (copy them off the box: a backup on the same SD
  card dies with it).
- Bad *data* degrades instead of failing: an invalid binding disables one control and shows on the
  dashboard; the panels still come up.
- One writer process (one worker), which matches ADR 0001. DB calls stay off the event loop.
- Alembic is deferred until the schema churns; branding stays in `config.toml` (read-only preview in
  the admin) until it needs to be editable.
