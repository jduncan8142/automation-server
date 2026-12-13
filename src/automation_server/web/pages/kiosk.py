"""``GET /kiosk``: the kiosk autostart URL (architecture §4.3, §14.3).

Resolves the **device** credential and sends the browser to its panel:

1. a valid pairing cookie → that cookie's panel;
2. an allowlisted client IP → the (first) ``allowlist`` panel whose CIDRs contain it;
3. ``open`` mode → ``/kiosk?panel=<slug>`` when that panel is open (the slug is not a secret), else the
   only panel when exactly one exists and it is open.

Then ``303 → /panel/<slug>``; otherwise ``303 → /pair`` (the pairing keypad). The answer depends on
cookies and the client address, so it is never cached. The kiosk launcher (``deploy/kiosk``) opens
this URL after ``/healthz`` answers; a panel page that loses its credential lands here again.
"""

from __future__ import annotations

from fasthtml.core import APIRouter as UIRouter
from starlette.requests import Request
from starlette.responses import RedirectResponse

from automation_server.auth.guards import NO_STORE, kiosk_credential
from automation_server.core.model import is_valid_slug

__all__ = ["router"]

router = UIRouter()


@router("/kiosk", methods=["get"], name="kiosk")
def kiosk(req: Request) -> RedirectResponse:
    requested = req.query_params.get("panel")
    if requested is not None and not is_valid_slug(requested):
        requested = None
    credential = kiosk_credential(req, requested)  # sync: DB (FastHTML runs sync handlers in a thread)
    target = f"/panel/{credential.slug}" if credential is not None else "/pair"
    return RedirectResponse(target, status_code=303, headers=dict(NO_STORE))
