"""``GET/POST /pair``: the pairing keypad (architecture §9.6).

- ``GET /pair``: a big 6-digit entry with an on-screen keypad (no OS keyboard; ``keypad.js``), in the
  app shell with the **system** theme (``app_page(home_href=None)``: the brand is not a link to the
  admin sign-in on a public wall panel).
- ``POST /pair``: reads ``code`` with ``await req.form()`` and redeems it through
  ``auth.panels.attempt_pairing_async`` (throttled per IP **and** globally; 10 failures while a code
  is outstanding burn every outstanding code). Success sets the pairing cookie (``as_panel``,
  HttpOnly, SameSite=Strict, 400 days) and answers ``303 → /panel/<slug>``. A refused attempt answers
  ``429`` with ``Retry-After`` and the keypad locked behind a friendly countdown; a wrong or expired
  code answers ``401`` with the keypad and a message (locked too when that failure started a wait).
  With ``security.pair_cidrs`` set, a post from outside those networks answers ``403`` before anything
  is charged, so a client elsewhere on the LAN cannot burn the outstanding codes.

The kiosk's unauthenticated form posts (``/pair``, ``/panel/{slug}/pin``, ``/panel/{slug}/theme``) carry
a few bytes; :func:`oversized_form` refuses a body over :data:`SMALL_FORM_MAX` (413) or one of unknown
length (411) *before* ``req.form()`` would buffer and parse it, so nobody on the LAN can exhaust a
small board's memory through them.
"""

from __future__ import annotations

import math
from typing import Any, Final

from fasthtml.common import Div, FtResponse, Link, Script
from fasthtml.core import APIRouter as UIRouter
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from automation_server.auth.guards import NO_STORE, client_ip
from automation_server.auth.panels import PAIRING_CODE_DIGITS, attempt_pairing_async, set_panel_cookie
from automation_server.auth.throttle import retry_after_header
from automation_server.services import services
from automation_server.web.beforeware import resolved_theme
from automation_server.web.components.assets import static_url
from automation_server.web.components.keypad import PairKeypad
from automation_server.web.components.layout import app_page

__all__ = ["BAD_CODE", "BURNED", "OUTSIDE_NETWORK", "SMALL_FORM_MAX", "oversized_form", "router"]

router = UIRouter()

SMALL_FORM_MAX: Final = 4096
"""Bytes a kiosk form post may carry (a code, a PIN or a theme name, plus the field names)."""


def oversized_form(req: Request, limit: int = SMALL_FORM_MAX) -> Response | None:
    """The refusal for a body too large to parse (413) or of unknown length (411), else None.

    Browsers always send ``Content-Length`` for these posts (urlencoded forms, ``fetch`` with a string
    body); a chunked upload has no business here."""
    length = req.headers.get("content-length")
    if length is None:
        if req.headers.get("transfer-encoding"):
            return Response("Length required", status_code=411, media_type="text/plain", headers=NO_STORE)
        return None  # no body at all
    if not length.strip().isdigit() or int(length) > limit:
        return Response("Request too large", status_code=413, media_type="text/plain", headers=NO_STORE)
    return None


BAD_CODE = "That code did not work. Check it and try again — codes expire after 10 minutes."
BURNED = "Too many wrong codes: the open codes were cancelled. Ask an administrator for a new one."
OUTSIDE_NETWORK = "Panels can't be paired from this network. Ask an administrator."


def _page(req: Request, *, error: str | None = None, retry_after: float | None = None) -> tuple[Any, ...]:
    svc = services(req)
    return (
        *app_page(
            "Pair this panel",
            # The keypad styles live in panel.css, which page_stylesheets() only adds on /panel/*. A
            # stylesheet <link> is allowed in <body> ("body-ok"); nested here it stays out of <head>, so
            # the shared head order (charset, title, color-scheme meta, shared CSS) is untouched, and it
            # still blocks rendering of the keypad that follows it (no flash of unstyled keys).
            Div(
                Link(rel="stylesheet", href=static_url("/static/css/panel.css")),
                PairKeypad(length=PAIRING_CODE_DIGITS, error=error, retry_after=retry_after),
                cls="pair-page",
            ),
            brand=svc.settings.brand,
            theme=resolved_theme(req),
            home_href=None,
        ),
        Script(type="module", src=static_url("/static/js/guard.js")),
        Script(type="module", src=static_url("/static/js/keypad.js")),
    )


@router("/pair", methods=["get"], name="pair")
def pair_page(req: Request) -> Any:
    return _page(req)  # public and identical for everyone: cacheable like other unauthenticated pages


@router("/pair", methods=["post"], name="pair_post")
async def pair_submit(req: Request) -> Any:
    svc = services(req)
    if (refused := oversized_form(req)) is not None:
        return refused
    form = await req.form()  # read explicitly (architecture §4.2 rule 5)
    # The keys fill a hidden ``code``; the no-JS fallback field has the same name. Take the first
    # one that holds anything, whichever of the two that is.
    code = next((c for v in form.getlist("code") if (c := str(v).strip())), "")[:32]
    attempt = await attempt_pairing_async(
        svc.auth.panels,
        svc.auth.pair_throttle,
        code=code,
        client_ip=client_ip(req),
        user_agent=(req.headers.get("user-agent") or "")[:256] or None,
        audit=svc.audit,
        networks=svc.settings.security.pair_cidrs,
    )
    if attempt.forbidden:
        return FtResponse(_page(req, error=OUTSIDE_NETWORK), status_code=403, headers=dict(NO_STORE))
    if attempt.result is not None:
        response = RedirectResponse(
            f"/panel/{attempt.result.credential.slug}", status_code=303, headers=dict(NO_STORE)
        )
        set_panel_cookie(response, attempt.result.cookie_value, https=svc.settings.server.https)
        return response
    headers = dict(NO_STORE)
    if attempt.retry_after > 0:
        headers["Retry-After"] = retry_after_header(attempt.retry_after)
    wait = math.ceil(attempt.retry_after) if attempt.retry_after > 0 else None
    if attempt.throttled:
        return FtResponse(_page(req, retry_after=wait), status_code=429, headers=headers)
    return FtResponse(
        _page(req, error=BURNED if attempt.burned else BAD_CODE, retry_after=wait),
        status_code=401,
        headers=headers,
    )
