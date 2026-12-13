"""Helpers shared by the kiosk tests (``test_kiosk*``, ``test_panel*``, ``test_pair*``).

One cookie jar = one browser profile (:func:`new_jar` / :func:`as_browser`), so "a second browser on
the same slug" is a second jar. Apps run through ``TestClient(create_app(settings))`` **as a context
manager** so the lifespan (migrations, demo seed, services) runs; PINs use a deliberately cheap Argon2
hasher (tests only).
"""

from __future__ import annotations

import json
import re
from base64 import b64encode
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import anyio
import itsdangerous
from fastapi.testclient import TestClient
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

from automation_server.app import create_app
from automation_server.auth.passwords import Passwords
from automation_server.clock import Clock
from automation_server.core.model import Panel, PanelAuthMode
from automation_server.services import Services
from automation_server.settings import Settings
from automation_server.web.components.assets import STATIC_DIR

SAME_ORIGIN = {"origin": "http://testserver"}
PIN = "246810"


def svc_of(client: TestClient) -> Services:
    return client.app_state["services"]


@contextmanager
def kiosk_client(
    make_settings: Callable[..., Settings],
    *,
    clock: Clock | None = None,
    client_addr: tuple[str, int] = ("testclient", 50000),
    pin: str | None = PIN,
    **overrides: Any,
) -> Iterator[TestClient]:
    """A running app on a copy of examples/demo, with the site PIN set (cheap hashing)."""
    app = create_app(make_settings(**overrides), clock=clock)
    with TestClient(app, client=client_addr) as client:
        svc = svc_of(client)
        cheap = Passwords(
            "recommended", hasher=PasswordHash((Argon2Hasher(memory_cost=1024, time_cost=1, parallelism=1),))
        )
        svc.auth.pins.passwords = cheap
        if pin is not None:
            svc.auth.pins.set_pin(pin, length=len(pin))
        yield client


def new_jar(client: TestClient) -> Any:
    """An empty cookie jar of the TestClient's HTTP library (one jar = one browser profile)."""
    return type(client.cookies)()


@contextmanager
def as_browser(client: TestClient, jar: Any) -> Iterator[TestClient]:
    """Use ``jar`` as the client's cookie jar for a while (changes are kept in ``jar``)."""
    previous = client.cookies
    client.cookies = jar
    try:
        yield client
    finally:
        saved = client.cookies
        client.cookies = previous
        if saved is not jar:
            jar.clear()
            jar.update(saved)


def pair(client: TestClient, slug: str = "main") -> str:
    """Pair the client's current cookie jar with ``slug``; returns the ``as_panel`` cookie value."""
    code, _ = svc_of(client).auth.panels.issue_pairing_code(slug)
    response = client.post("/pair", data={"code": code}, headers=SAME_ORIGIN, follow_redirects=False)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == f"/panel/{slug}"
    value = client.cookies.get("as_panel")
    assert value
    return value


def elevate(client: TestClient, slug: str = "main", pin: str = PIN) -> None:
    """Enter the PIN from the client's current jar (which must hold a panel credential)."""
    response = client.post(f"/panel/{slug}/pin", data={"pin": pin}, headers=SAME_ORIGIN)
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "redirect": f"/panel/{slug}/advanced"}


def set_site_mode(client: TestClient, mode: PanelAuthMode | str) -> None:
    svc_of(client).repo.set_setting("panel.auth_mode", PanelAuthMode(mode).value)


def set_panel_auth(
    client: TestClient, slug: str, mode: PanelAuthMode | None, cidrs: tuple[str, ...] = ()
) -> None:
    repo = svc_of(client).repo
    panel = repo.get_panel(slug)
    assert panel is not None
    repo.upsert_panel(panel.model_copy(update={"auth_mode": mode, "allowed_cidrs": cidrs}))


def add_panel(client: TestClient, slug: str, name: str | None = None, **fields: Any) -> None:
    """Create a panel in the DB and reload the live site so pages and sockets see it."""
    svc = svc_of(client)
    svc.repo.upsert_panel(Panel(slug=slug, name=name or slug.title(), **fields))
    client.portal.call(svc.controls.reload)  # type: ignore[union-attr]


def sign_in(client: TestClient, role: str = "admin", username: str = "grace") -> str:
    """A real login session for a new user with ``role``; sets ``as_session``. Returns the raw sid."""
    svc = svc_of(client)
    user = svc.repo.create_user(username, role=role, pw_hash="not-a-real-hash")
    sid = svc.auth.sessions.create(user.id)
    signer = itsdangerous.TimestampSigner(str(svc.secrets.session_key))
    client.cookies.set("as_session", signer.sign(b64encode(json.dumps({"sid": sid}).encode())).decode())
    return sid


def recv(ws: Any, timeout: float = 5.0) -> dict[str, Any]:
    """The next JSON frame of a TestClient websocket, failing after ``timeout`` (no hung tests).

    Raises ``WebSocketDisconnect`` (with the close code) when the server closed the socket."""

    async def get() -> Any:
        with anyio.fail_after(timeout):
            return await ws._send_rx.receive()

    try:
        message = ws.portal.call(get)
    except TimeoutError:
        raise TimeoutError(f"no websocket frame (and no close) within {timeout} s") from None
    ws._raise_on_close(message)
    return json.loads(message["text"])


def recv_until(ws: Any, match: Callable[[dict[str, Any]], bool], *, limit: int = 30) -> list[dict[str, Any]]:
    """Frames up to and including the first one ``match`` accepts (fails after ``limit`` frames)."""
    seen = []
    for _ in range(limit):
        frame = recv(ws)
        seen.append(frame)
        if match(frame):
            return seen
    raise AssertionError(f"no matching frame in {seen!r}")


def hello(ws: Any, section: str = "main") -> dict[str, Any]:
    ws.send_json({"type": "hello", "build": "test", "section": section})
    return recv_until(ws, lambda m: m["type"] == "snapshot")[-1]


def panel_css() -> str:
    """``static/css/panel.css`` without its comments."""
    text = (STATIC_DIR / "css" / "panel.css").read_text(encoding="utf-8")
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def css_block(css: str, head: str) -> tuple[int, str]:
    """``(offset, body)`` of the first rule or at-rule whose prelude is exactly ``head`` (brace matched)."""
    match = re.search(r"(?:^|[;}\s])" + re.escape(head) + r"\s*\{", css)
    assert match, f"no {head!r} block"
    depth, i = 1, match.end()
    while depth:
        depth += {"{": 1, "}": -1}.get(css[i], 0)
        i += 1
    return match.start(), css[match.end() : i - 1]


def css_px(body: str, prop: str) -> float:
    """The px value of a declaration (``--side: 46px``) in a rule body."""
    match = re.search(re.escape(prop) + r"\s*:\s*([\d.]+)px", body)
    assert match, f"no {prop} in {body!r}"
    return float(match.group(1))


def test_support_helpers_are_importable() -> None:
    assert SAME_ORIGIN["origin"].startswith("http://") and PIN.isdigit()
