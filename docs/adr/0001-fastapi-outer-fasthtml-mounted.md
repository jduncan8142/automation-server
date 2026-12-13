# 0001. FastAPI is the outer app; FastHTML is mounted at "/"

- Status: accepted
- Date: 2026-10-18
- Sources: architecture §0, §4; `docs/research/fasthtml-fastapi.md` §2, §6, §10

## Context

The server needs server-rendered pages (kiosk panels, admin console), a JSON API, JSON WebSockets for
live state, one lifespan that owns device connections, and strict security middleware. FastHTML is
productive for the pages but its `fast_app()` helper adds CDN headers, a static route with a path
traversal bug, its own session middleware and a `.sesskey` file in the working directory. FastAPI is
better at the API, WebSockets, dependency-checked permissions and middleware order.

## Decision

- `create_app(settings)` builds a **FastAPI** app that owns the lifespan, all middleware (TrustedHost,
  security headers, admin networks, Origin check, sessions), `/api/v1`, `/ws/panel/{slug}`, `/ws/admin`,
  `/healthz`, `/static` and `/brand`.
- A **FastHTML** app (`FastHTML(sess_cls=None, default_hdrs=False, canonical=False, secret_key=...)`,
  never `fast_app()`) is mounted at `/` **last**; anything registered after the mount is unreachable.
- Every FastHTML route lives in a page module, on an `APIRouter`, with an **explicit path and `name=`**.
  No `from fasthtml.common import *` outside `web/`.
- Services are shared through lifespan state (`conn.state.services`), never `app.state` (inside the
  mount `req.app` is the FastHTML app). The mounted app's lifespan never runs.
- One uvicorn worker, always: device sessions live in the process.

## Consequences

- One process, one lifespan, one session cookie; WebSocket authorization happens inside handlers
  (beforeware does not run on sockets).
- Guardrail tests enforce the wiring rules (`tests/test_app_smoke.py`, `tests/test_guardrails.py`): the
  mount is last, routes are named, no CDN headers, no star imports outside `web/`.
- FastAPI's built-in Swagger UI is off (it loads from a CDN and uses inline scripts); the OpenAPI
  document is served admin-only at `/api/openapi.json`.
- Horizontal scaling is out of scope; a single small box serves a site.
