"""Shared helpers for the F2c admin page tests (users, security, audit, settings, brand, system).

Not a test module by content: it only holds helpers the ``test_admin_*`` modules import.

- :func:`login` creates a real user (with a cheap Argon2 hasher swapped into the live ``Passwords``)
  and a real server-side session, and puts the signed ``as_session`` cookie on the client, so guards,
  session revocation and the hub all behave as in production.
- :func:`hx_post` / :func:`hx_get` send ``HX-Request`` (the CSRF middleware wants it on a
  cookie-authenticated mutation without ``Origin``, and htmx always sends it).
- :func:`audit_rows` flushes the non-blocking audit writer and returns what reached the database.
- :class:`FakeSocket` + :func:`open_socket` register a fake WebSocket in the hub for a user/session,
  to check that revocations close sockets with 4401; :func:`open_panel_socket` does the same for a
  kiosk socket of one panel (with or without a pairing token).
"""

from __future__ import annotations

import json
import re
from base64 import b64encode
from dataclasses import dataclass, field
from typing import Any

import httpx
import itsdangerous
from fastapi.testclient import TestClient
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

from automation_server.auth.sessions import hash_sid
from automation_server.db.repo import AuditRecord, UserRecord
from automation_server.live.hub import Connection
from automation_server.services import Services

PASSWORD = "violet seashells under amber skies"
HX = {"HX-Request": "true"}
SAME_ORIGIN = {"origin": "http://testserver"}


def svc_of(client: TestClient) -> Services:
    return client.app_state["services"]


def cheap_passwords(client: TestClient) -> None:
    """Swap a tiny Argon2 profile into the live ``Passwords`` (tests only; hashing stays real)."""
    passwords = svc_of(client).auth.passwords
    passwords._hasher = PasswordHash((Argon2Hasher(memory_cost=1024, time_cost=1, parallelism=1),))
    passwords.__dict__.pop("dummy_hash", None)


def make_user(
    client: TestClient,
    username: str,
    role: str = "admin",
    *,
    password: str = PASSWORD,
    active: bool = True,
    display_name: str | None = None,
) -> UserRecord:
    cheap_passwords(client)
    svc = svc_of(client)
    return svc.repo.create_user(
        username,
        role=role,
        pw_hash=svc.auth.passwords.hash(password),
        display_name=display_name,
        active=active,
    )


def session_cookie(client: TestClient, user: UserRecord, *, ip: str = "testclient") -> tuple[str, str]:
    """A new live session for ``user``: ``(cookie value, sid_hash)``."""
    svc = svc_of(client)
    sid = svc.auth.sessions.create(user.id, ip=ip, user_agent="Mozilla/5.0 (X11; Linux x86_64) Chrome/141.0")
    signer = itsdangerous.TimestampSigner(str(svc.secrets.session_key))
    return signer.sign(b64encode(json.dumps({"sid": sid}).encode())).decode(), hash_sid(sid)


def sign_in(client: TestClient, user: UserRecord) -> str:
    """Sign the client in as ``user``; returns the session's ``sid_hash``."""
    cookie, sid_hash = session_cookie(client, user)
    client.cookies.set("as_session", cookie)
    return sid_hash


def login(client: TestClient, role: str = "admin", username: str | None = None) -> UserRecord:
    user = make_user(client, username or f"{role}1", role=role, display_name=f"{role.title()} One")
    sign_in(client, user)
    return user


def hx_post(client: TestClient, url: str, data: Any = None, **kwargs: Any) -> httpx.Response:
    headers = {**HX, **kwargs.pop("headers", {})}
    return client.post(url, data=data, headers=headers, follow_redirects=False, **kwargs)


def hx_get(client: TestClient, url: str, **kwargs: Any) -> httpx.Response:
    headers = {**HX, **kwargs.pop("headers", {})}
    return client.get(url, headers=headers, follow_redirects=False, **kwargs)


def plain(text: str) -> str:
    """Page text with no-break and thin spaces as plain spaces (``5\u00a0s\u2009–\u20091\u00a0d``)."""
    return text.replace("\u00a0", " ").replace("\u2009", " ")


def triggers(response: httpx.Response) -> dict[str, Any]:
    raw = response.headers.get("hx-trigger")
    return json.loads(raw) if raw else {}


def toast(response: httpx.Response) -> tuple[str, str] | None:
    detail = triggers(response).get("toast")
    return (detail["message"], detail["kind"]) if detail else None


def audit_rows(client: TestClient, **filters: Any) -> list[AuditRecord]:
    svc = svc_of(client)
    client.portal.call(svc.audit.drain)  # type: ignore[union-attr]
    return svc.repo.query_audit(**filters, limit=1000)


def audit_actions(client: TestClient) -> list[str]:
    return [r.action for r in audit_rows(client)]


def assert_csp_safe(html: str) -> None:
    """No ``style=`` attributes, inline handlers, inline script bodies or external URLs."""
    assert not re.search(r"\sstyle\s*=", html)
    assert not re.search(r"\son[a-z]+\s*=", html)
    for attrs, body in re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.DOTALL):
        assert body.strip() == "" or 'type="application/json"' in attrs
    assert not re.search(r"""(?:src|href|action)=["'](?:https?:)?//""", html)


@dataclass
class FakeSocket:
    """The parts of a Starlette ``WebSocket`` the hub uses."""

    sent: list[str] = field(default_factory=list)
    close_code: int | None = None

    async def send_text(self, text: str) -> None:
        self.sent.append(text)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.close_code = code


def open_socket(
    client: TestClient, *, user_id: int | None = None, session_hash: str | None = None
) -> tuple[FakeSocket, Connection]:
    svc = svc_of(client)
    socket = FakeSocket()

    async def register() -> Connection:
        return await svc.hub.register(
            socket,  # type: ignore[arg-type]
            kind="admin",
            ip=None,
            user_id=user_id,
            session_hash=session_hash,
        )

    return socket, client.portal.call(register)  # type: ignore[union-attr]


def open_panel_socket(
    client: TestClient, slug: str, *, token_id: str | None = None, ip: str | None = None
) -> tuple[FakeSocket, Connection]:
    svc = svc_of(client)
    socket = FakeSocket()

    async def register() -> Connection:
        return await svc.hub.register(
            socket,  # type: ignore[arg-type]
            kind="panel",
            panel_slug=slug,
            ip=ip,
            token_id=token_id,
        )

    return socket, client.portal.call(register)  # type: ignore[union-attr]


def connected(client: TestClient, conn: Connection) -> bool:
    return svc_of(client).hub.connection(conn.id) is not None
