#!/usr/bin/env python3
"""End-to-end smoke test of a real server process (architecture §12 "Smoke"; CI runs it after the tests).

    uv run python scripts/smoke.py [--panel-auth pairing|open] [--keep]

It creates a temporary data directory from ``examples/demo`` (``automation-server init --from``),
starts ``automation-server serve`` (uvicorn, one worker) on a free loopback port and checks, in order:

1. ``GET /healthz`` answers ``{"ok": true, "build": ...}``;
2. ``GET /kiosk`` without a credential redirects to ``/pair``, and ``/pair`` renders with the CSP header;
3. a panel credential. **pairing** (default): ``automation-server panel pair-code main`` issues a code
   and ``POST /pair`` redeems it, which must set the ``as_panel`` cookie, after which ``/kiosk`` leads to
   the panel. **open**: the site setting ``panel.auth_mode`` is switched to ``open`` (as Admin →
   Security would) and no credential is used;
4. ``GET /panel/main`` renders for that credential;
5. ``WS /ws/panel/main``: ``hello`` → ``snapshot`` (main controls present, same build as ``/healthz``),
   then a ``cmd`` → ``ack`` (ok) plus a ``state`` push for that control;
6. ``SIGINT`` stops the server: the open socket is closed with 1012 and the process exits with 0.

Exit status 0 when every check passes, 1 otherwise (the server log is printed).
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.sync.client import ClientConnection, connect
from websockets.typing import Origin

REPO = Path(__file__).resolve().parents[1]
PACK = REPO / "examples" / "demo"
PANEL = "main"
MAIN_CONTROLS = frozenset({"room.lights", "room.volume"})  # the demo panel's main section
COMMAND = {"control": "room.lights", "op": "select", "value": "half"}
PANEL_COOKIE = "as_panel"
STARTUP_TIMEOUT_S = 30.0
STEP_TIMEOUT_S = 10.0
SHUTDOWN_TIMEOUT_S = 20.0
CLOSE_SERVICE_RESTART = 1012


class SmokeError(Exception):
    """A failed check (the message says which and why)."""


@dataclass(frozen=True, slots=True)
class Response:
    status: int
    headers: http.client.HTTPMessage
    body: bytes

    def header(self, name: str) -> str:
        return self.headers.get(name, "")

    def cookie(self, name: str) -> str | None:
        for raw in self.headers.get_all("set-cookie") or []:
            jar = SimpleCookie()
            jar.load(raw)
            if name in jar and jar[name].value:
                return jar[name].value
        return None

    def json(self) -> Any:
        return json.loads(self.body)


# --------------------------------------------------------------------------- helpers
def say(message: str) -> None:
    print(message, flush=True)


def check(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeError(message)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def clean_env() -> dict[str, str]:
    """The child never sees the caller's AUTOMATION_* / STATE_DIRECTORY settings or proxies."""
    drop = ("AUTOMATION_", "STATE_DIRECTORY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(drop)}
    env["PYTHONUNBUFFERED"] = "1"
    return env


def cli(data_dir: Path, *args: str, timeout: float = 60.0) -> str:
    """Run ``automation-server --data-dir DATA_DIR ARGS`` with this interpreter; return its stdout."""
    command = [sys.executable, "-m", "automation_server", "--data-dir", str(data_dir), *args]
    result = subprocess.run(  # noqa: S603 - fixed argv: this interpreter and literal arguments
        command, capture_output=True, text=True, timeout=timeout, env=clean_env(), check=False
    )
    if result.returncode != 0:
        output = f"{result.stdout}{result.stderr}"
        raise SmokeError(f"`automation-server {' '.join(args)}` exited {result.returncode}:\n{output}")
    return result.stdout


class Http:
    """A tiny HTTP client that never follows redirects and always sends a same-origin ``Origin``."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.origin = f"http://127.0.0.1:{port}"

    def request(
        self,
        method: str,
        path: str,
        *,
        form: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Response:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=STEP_TIMEOUT_S)
        try:
            body = None
            send = {"Accept": "text/html,application/json", **(headers or {})}
            if form is not None:
                body = urlencode(form)
                send.setdefault("Content-Type", "application/x-www-form-urlencoded")
            if method != "GET":
                send.setdefault("Origin", self.origin)
            conn.request(method, path, body=body, headers=send)
            raw = conn.getresponse()
            return Response(raw.status, raw.headers, raw.read())
        finally:
            conn.close()


# --------------------------------------------------------------------------- server process
@dataclass
class Server:
    process: subprocess.Popen[bytes]
    log_path: Path
    port: int

    def log(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def stop(self, timeout: float = SHUTDOWN_TIMEOUT_S) -> int | None:
        """SIGINT (uvicorn's graceful shutdown), then SIGKILL; returns the exit code."""
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGINT)
            try:
                self.process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
                return None
        return self.process.returncode


@contextmanager
def running_server(data_dir: Path, port: int, log_path: Path) -> Iterator[Server]:
    command = [
        sys.executable, "-m", "automation_server", "--data-dir", str(data_dir),
        "serve", "--host", "127.0.0.1", "--port", str(port), "--log-level", "info",
    ]  # fmt: skip
    with log_path.open("wb") as log_file:
        process = subprocess.Popen(  # noqa: S603 - fixed argv: this interpreter and literal arguments
            command, stdout=log_file, stderr=subprocess.STDOUT, env=clean_env(), cwd=data_dir.parent
        )
    server = Server(process, log_path, port)
    try:
        yield server
    finally:
        server.stop()


def wait_healthy(server: Server, http: Http) -> dict[str, Any]:
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    last = "no answer"
    while time.monotonic() < deadline:
        if server.process.poll() is not None:
            raise SmokeError(f"the server exited during startup with {server.process.returncode}")
        try:
            response = http.request("GET", "/healthz")
        except OSError as exc:
            last = str(exc)
        else:
            if response.status == 200:
                return dict(response.json())
            last = f"HTTP {response.status}"
        time.sleep(0.2)
    raise SmokeError(f"/healthz did not answer within {STARTUP_TIMEOUT_S:.0f} s ({last})")


# --------------------------------------------------------------------------- checks
def check_health(health: Mapping[str, Any]) -> str:
    check(health.get("ok") is True, f"/healthz: expected ok=true, got {health!r}")
    build = health.get("build")
    check(isinstance(build, str) and bool(build), f"/healthz: no build id in {health!r}")
    return str(build)


def check_kiosk_goes_to_pair(http: Http) -> None:
    kiosk = http.request("GET", "/kiosk")
    location = kiosk.header("location")
    check(
        kiosk.status in (302, 303, 307),
        f"/kiosk without a credential: expected a redirect, not {kiosk.status}",
    )
    check(location == "/pair", f"/kiosk without a credential redirected to {location!r}, not /pair")
    pair = http.request("GET", "/pair")
    check(pair.status == 200, f"GET /pair: expected 200, got {pair.status}")
    check(pair.header("content-type").startswith("text/html"), "GET /pair: not an HTML page")
    csp = pair.header("content-security-policy")
    check("script-src 'self'" in csp, f"GET /pair: missing or weak Content-Security-Policy ({csp!r})")


def pair_panel(http: Http, data_dir: Path) -> str:
    """Issue a code with the CLI, redeem it at ``POST /pair``; returns the ``as_panel`` cookie value."""
    output = cli(data_dir, "panel", "pair-code", PANEL)
    match = re.search(r"\b(\d{6})\b", output)
    if match is None:
        raise SmokeError(f"`panel pair-code` printed no 6-digit code: {output!r}")
    response = http.request("POST", "/pair", form={"code": match.group(1)})
    check(response.status != 501, "POST /pair is not implemented in this build (the stub answers 501)")
    cookie = response.cookie(PANEL_COOKIE)
    if cookie is None:
        raise SmokeError(
            f"POST /pair with a fresh code set no {PANEL_COOKIE} cookie (HTTP {response.status}, "
            f"location {response.header('location')!r})"
        )
    # A native form post gets a redirect; a fetch()-driven keypad may get HX-Redirect or a JSON body.
    target = response.header("location") or response.header("hx-redirect")
    if target:
        check(target.endswith(f"/panel/{PANEL}"), f"POST /pair sent the kiosk to {target!r}, not the panel")
    kiosk = http.request("GET", "/kiosk", headers={"Cookie": f"{PANEL_COOKIE}={cookie}"})
    check(
        kiosk.header("location").endswith(f"/panel/{PANEL}"),
        f"/kiosk with the pairing cookie redirected to {kiosk.header('location')!r}",
    )
    return cookie


def open_panels(data_dir: Path) -> None:
    """Switch the site to ``open`` panel auth, as Admin → Security does (the setting is read live)."""
    from automation_server.db.engine import Database
    from automation_server.db.repo import Repo

    db = Database(data_dir / "app.db")
    try:
        Repo(db).set_setting("panel.auth_mode", "open")
    finally:
        db.close()


def check_panel_page(http: Http, cookie: str | None) -> None:
    headers = {"Cookie": f"{PANEL_COOKIE}={cookie}"} if cookie else {}
    page = http.request("GET", f"/panel/{PANEL}", headers=headers)
    check(page.status == 200, f"GET /panel/{PANEL}: expected 200, got {page.status}")
    check(page.header("content-type").startswith("text/html"), f"GET /panel/{PANEL}: not an HTML page")


def receive(ws: ClientConnection, *wanted: str, timeout: float = STEP_TIMEOUT_S) -> dict[str, Any]:
    """The next message whose type is one of ``wanted`` (others are skipped); an ``error`` frame fails."""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SmokeError(f"no {' or '.join(wanted)} message within {timeout:.0f} s")
        try:
            message = json.loads(ws.recv(timeout=remaining))
        except TimeoutError:
            continue
        except ConnectionClosed as exc:
            code = exc.rcvd.code if exc.rcvd else None
            raise SmokeError(f"the panel socket closed (code {code}) while waiting for {wanted}") from exc
        if message.get("type") == "error":
            raise SmokeError(f"the panel socket answered with an error frame: {message!r}")
        if message.get("type") in wanted:
            return dict(message)


def send(ws: ClientConnection, message: Mapping[str, Any]) -> None:
    """Send one frame; a socket the server already closed fails with its close code and error frame."""
    try:
        ws.send(json.dumps(message))
    except ConnectionClosed as exc:
        code = exc.rcvd.code if exc.rcvd else None
        frames: list[str] = []
        with suppress(ConnectionClosed, TimeoutError):  # frames that arrived before the close
            while len(frames) < 5:
                frames.append(str(ws.recv(timeout=0.1)))
        detail = f": {'; '.join(frames)}" if frames else ""
        raise SmokeError(f"the server closed the panel socket with code {code}{detail}") from exc


def check_panel_socket(ws: ClientConnection, build: str) -> None:
    send(ws, {"type": "hello", "build": build, "section": "main"})
    snapshot = receive(ws, "snapshot")
    state = snapshot.get("state") or {}
    missing = MAIN_CONTROLS - set(state)
    check(not missing, f"snapshot lacks main-section controls {sorted(missing)}: {sorted(state)}")
    check(snapshot.get("build") == build, f"snapshot build {snapshot.get('build')!r} != /healthz {build!r}")
    check(isinstance(snapshot.get("now"), int), "snapshot has no server time ('now')")

    # The optimistic ``state`` push may arrive before or after the ``ack``: accept either order.
    send(ws, {"type": "cmd", "id": 1, **COMMAND})
    deadline = time.monotonic() + STEP_TIMEOUT_S
    acked = pushed = False
    while not (acked and pushed):
        message = receive(ws, "ack", "state", timeout=max(0.1, deadline - time.monotonic()))
        if message["type"] == "ack":
            check(message.get("id") == 1, f"ack for an unknown command: {message!r}")
            check(message.get("ok") is True, f"the command was refused: {message!r}")
            acked = True
        elif message.get("control") == COMMAND["control"] and message.get("value") == COMMAND["value"]:
            pushed = True


def expect_restart_close(ws: ClientConnection) -> int | None:
    """Wait for the server to close the socket during shutdown; returns the close code."""
    deadline = time.monotonic() + SHUTDOWN_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            ws.recv(timeout=max(0.1, deadline - time.monotonic()))
        except TimeoutError:
            continue
        except ConnectionClosed as exc:
            return exc.rcvd.code if exc.rcvd else None
    return None


# --------------------------------------------------------------------------- main
def run(panel_auth: str, workdir: Path) -> None:
    data_dir = workdir / "instance"
    log_path = workdir / "server.log"
    say(f"data dir: {data_dir}")
    cli(data_dir, "init", "--from", str(PACK))
    say("ok   init --from examples/demo")

    port = free_port()
    http = Http(port)
    with running_server(data_dir, port, log_path) as server:
        try:
            build = check_health(wait_healthy(server, http))
            say(f"ok   GET /healthz (build {build}, port {port})")
            check_kiosk_goes_to_pair(http)
            say("ok   GET /kiosk -> /pair; /pair renders with CSP")

            cookie: str | None = None
            if panel_auth == "pairing":
                cookie = pair_panel(http, data_dir)
                say("ok   pair-code + POST /pair -> as_panel cookie; /kiosk -> /panel/main")
            else:
                open_panels(data_dir)
                say("ok   panel.auth_mode = open")
            check_panel_page(http, cookie)
            say(f"ok   GET /panel/{PANEL}")

            headers = {"Cookie": f"{PANEL_COOKIE}={cookie}"} if cookie else {}
            with connect(
                f"ws://127.0.0.1:{port}/ws/panel/{PANEL}",
                origin=Origin(http.origin),
                additional_headers=headers,
                open_timeout=STEP_TIMEOUT_S,
                close_timeout=5,
                proxy=None,
            ) as ws:
                check_panel_socket(ws, build)
                say("ok   WS hello -> snapshot; cmd -> ack + state push")
                server.process.send_signal(signal.SIGINT)
                code = expect_restart_close(ws)
            check(
                code == CLOSE_SERVICE_RESTART, f"shutdown closed the socket with {code}, not 1012 (restart)"
            )
            exit_code = server.stop()
            check(exit_code == 0, f"the server exited with {exit_code} after SIGINT")
            say("ok   SIGINT -> socket closed 1012, server exited 0")
        except Exception:
            server.stop()
            say("----- server log -----")
            say(server.log().rstrip() or "(empty)")
            say("----------------------")
            raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--panel-auth",
        choices=["pairing", "open"],
        default="pairing",
        help="how the panel socket is authorized (default: pairing via the CLI and POST /pair)",
    )
    parser.add_argument("--keep", action="store_true", help="keep the temporary data dir and server log")
    args = parser.parse_args(argv)

    workdir = Path(tempfile.mkdtemp(prefix="automation-smoke-"))
    started = time.monotonic()
    try:
        run(args.panel_auth, workdir)
    except (SmokeError, OSError, subprocess.SubprocessError, WebSocketException) as exc:
        say(f"FAIL {exc}")
        return 1
    finally:
        if args.keep:
            say(f"kept: {workdir}")
        else:
            with suppress(OSError):
                shutil.rmtree(workdir)
    say(f"smoke: all checks passed in {time.monotonic() - started:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
