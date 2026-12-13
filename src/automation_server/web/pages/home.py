"""``GET /``: to ``/admin`` with a live session, otherwise ``/login`` — or ``/setup`` on first run (no
user yet and the setup page available), so someone browsing to a new server finds it.
"""

from __future__ import annotations

from fasthtml.common import Redirect
from fasthtml.core import APIRouter as UIRouter
from starlette.requests import Request

from automation_server.auth.guards import current_user
from automation_server.services import services
from automation_server.web.pages.setup import setup_available

__all__ = ["router"]

router = UIRouter()


@router("/", methods=["get"], name="home")
def home(req: Request) -> Redirect:
    if current_user(req) is not None:
        return Redirect("/admin")
    return Redirect("/setup" if setup_available(services(req)) else "/login")
