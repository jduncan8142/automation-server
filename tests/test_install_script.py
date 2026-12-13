"""Behaviour of ``deploy/install.sh`` pieces that do not need root (docs/runbooks/install-server.md).

The installer itself needs root and systemd, so these tests lift single functions out of it and run them
in a small bash harness with a fake ``systemctl`` on ``PATH`` (it records its arguments):

- an update interrupted while the service is stopped (Ctrl-C, a dropped SSH session, ``kill``, a closed
  output pipe) starts the service again, as the runbooks promise;
- ``--prefix``/``--data-dir`` under ``/home`` or ``/root`` are refused (the unit runs with
  ``ProtectHome=yes``);
- the health probe is quiet while the server starts, explains an ``allowed_hosts`` refusal and fails the
  run when the server never answers.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import IO

import pytest

REPO = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO / "deploy" / "install.sh"
UNIT = "automation-server.service"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash is not installed")


def shell_function(name: str, text: str | None = None) -> str:
    """The definition of shell function ``name`` in install.sh (one-liner or ``name() {`` ... ``}``)."""
    text = INSTALL_SH.read_text(encoding="utf-8") if text is None else text
    match = re.search(rf"^{re.escape(name)}\(\) \{{.*?(?:; \}}$|^\}}$)", text, re.MULTILINE | re.DOTALL)
    assert match, f"install.sh has no function {name}()"
    return match.group(0)


def test_shell_function_extracts_one_liners_and_blocks() -> None:
    text = 'log() { printf "%s" "$*"; }\nfoo() { # comment\n    echo a\n}\nbar() {\n    echo b\n}\n'
    assert shell_function("log", text) == 'log() { printf "%s" "$*"; }'
    assert shell_function("foo", text) == "foo() { # comment\n    echo a\n}"


@pytest.fixture
def fake_bin(tmp_path: Path) -> Path:
    """A directory with a ``systemctl`` that appends its arguments to ``systemctl.log`` and succeeds."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    systemctl = bin_dir / "systemctl"
    systemctl.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$SYSTEMCTL_LOG"\nexit 0\n', encoding="utf-8")
    systemctl.chmod(0o755)
    return bin_dir


def harness_env(tmp_path: Path, fake_bin: Path) -> dict[str, str]:
    return {
        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        "SYSTEMCTL_LOG": str(tmp_path / "systemctl.log"),
        "LC_ALL": "C",
    }


def systemctl_calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "systemctl.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def read_until(stream: IO[str] | IO[bytes], marker: str) -> None:
    """Read lines from the harness until one contains ``marker`` (fails at end of output)."""
    for line in iter(stream.readline, b"" if isinstance(stream.read(0), bytes) else ""):
        if marker in (line.decode() if isinstance(line, bytes) else line):
            return
    raise AssertionError(f"the harness ended before printing {marker!r}")


def wait_for_child(pid: int, name: str, timeout: float = 5.0) -> None:
    """Wait until process ``pid`` has a child running ``name`` (Linux /proc; a short sleep elsewhere)."""
    children = Path(f"/proc/{pid}/task/{pid}/children")
    if not children.exists():
        time.sleep(0.5)
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for child in children.read_text(encoding="utf-8").split():
            try:
                if Path(f"/proc/{child}/comm").read_text(encoding="utf-8").strip() == name:
                    return
            except OSError:
                continue
        time.sleep(0.02)
    raise AssertionError(f"process {pid} never started {name!r}")


def write_harness(tmp_path: Path, body: str, *functions: str, prelude: str = "") -> Path:
    script = tmp_path / "harness.sh"
    defs = "\n".join(shell_function(name) for name in functions)
    script.write_text(
        f"set -euo pipefail\nUNIT={UNIT}\nWAS_ACTIVE=0\nRESTART_ON_EXIT=0\n{prelude}\n{defs}\n{body}\n",
        encoding="utf-8",
    )
    return script


# =========================================================================== interrupted update (F03)
UPDATE_FUNCTIONS = ("log", "warn", "die", "restart_after_failure", "stop_for_update")
STOPPED = [f"is-active --quiet {UNIT}", f"stop {UNIT}"]


def run_update_harness(tmp_path: Path, fake_bin: Path, body: str) -> subprocess.CompletedProcess[str]:
    script = write_harness(tmp_path, f"stop_for_update\n{body}", *UPDATE_FUNCTIONS)
    return subprocess.run(  # noqa: S603 - fixed argv: bash on a harness written by this test
        [str(BASH), str(script)],
        env=harness_env(tmp_path, fake_bin),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_a_failed_update_starts_the_service_again(tmp_path: Path, fake_bin: Path) -> None:
    result = run_update_harness(tmp_path, fake_bin, "false  # e.g. uv sync failed")
    assert result.returncode == 1
    assert systemctl_calls(tmp_path) == [*STOPPED, f"start {UNIT}"]
    assert "again" in result.stderr


def test_a_finished_update_is_not_started_twice(tmp_path: Path, fake_bin: Path) -> None:
    result = run_update_harness(tmp_path, fake_bin, 'systemctl restart "$UNIT"\nRESTART_ON_EXIT=0')
    assert result.returncode == 0, result.stderr
    assert systemctl_calls(tmp_path) == [*STOPPED, f"restart {UNIT}"]
    assert "warning" not in result.stderr


def test_a_service_that_was_not_running_is_left_alone(tmp_path: Path, fake_bin: Path) -> None:
    (fake_bin / "systemctl").write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$SYSTEMCTL_LOG"\n[ "$1" != is-active ]\n', encoding="utf-8"
    )
    result = run_update_harness(tmp_path, fake_bin, "false")
    assert result.returncode == 1
    assert systemctl_calls(tmp_path) == [f"is-active --quiet {UNIT}"]


@pytest.mark.parametrize(
    ("sig", "status"),
    [(signal.SIGINT, 130), (signal.SIGHUP, 129), (signal.SIGTERM, 143)],
    ids=["ctrl-c", "ssh-hangup", "kill"],
)
def test_an_interrupted_update_starts_the_service_again(
    tmp_path: Path, fake_bin: Path, sig: signal.Signals, status: int
) -> None:
    """The signal goes to the whole process group, as a terminal sends it, while a slow step (uv sync)
    runs in the foreground with the service stopped."""
    script = write_harness(tmp_path, "stop_for_update\necho stopped\nsleep 30\nlog done", *UPDATE_FUNCTIONS)
    process = subprocess.Popen(  # noqa: S603 - fixed argv: bash on a harness written by this test
        [str(BASH), str(script)],
        env=harness_env(tmp_path, fake_bin),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert process.stdout is not None
        read_until(process.stdout, "stopped")
        wait_for_child(process.pid, "sleep")  # signal the slow step itself, not the gap before it
        os.killpg(process.pid, sig)
        out, err = process.communicate(timeout=20)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
    assert systemctl_calls(tmp_path) == [*STOPPED, f"start {UNIT}"], err
    assert process.returncode == status, (process.returncode, err)
    assert "started again" in err and "done" not in out


def test_a_closed_output_pipe_still_starts_the_service_again(tmp_path: Path, fake_bin: Path) -> None:
    """``install.sh 2>&1 | head -3``: once the reader is gone, every write raises SIGPIPE. The restart must
    not depend on printing anything first."""
    body = "stop_for_update\necho stopped\nsleep 1\nfor i in 1 2 3; do log step $i; warn step $i; done"
    script = write_harness(tmp_path, body, *UPDATE_FUNCTIONS)
    process = subprocess.Popen(  # noqa: S603 - fixed argv: bash on a harness written by this test
        [str(BASH), str(script)],
        env=harness_env(tmp_path, fake_bin),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        assert process.stdout is not None
        read_until(process.stdout, "stopped")
        process.stdout.close()  # the reader goes away, as `head` does
        process.wait(timeout=20)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    assert systemctl_calls(tmp_path) == [*STOPPED, f"start {UNIT}"]
    assert process.returncode != 0


def test_runbooks_promise_the_restart_and_suggest_a_detached_session() -> None:
    operations = (REPO / "docs" / "runbooks" / "operations.md").read_text(encoding="utf-8")
    install = (REPO / "docs" / "runbooks" / "install-server.md").read_text(encoding="utf-8")
    assert "interrupted" in operations and "tmux" in operations
    assert "interrupted" in install


# =========================================================================== --prefix / --data-dir (F16)
def check_dir(tmp_path: Path, option: str, path: str) -> subprocess.CompletedProcess[str]:
    script = write_harness(tmp_path, 'check_dir_option "$1" "$2"\necho ok', "die", "check_dir_option")
    return subprocess.run(  # noqa: S603 - fixed argv: bash on a harness written by this test
        [str(BASH), str(script), option, path],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


@pytest.mark.parametrize(
    "path",
    [
        "/home/admin/automation-server", "/home/admin/asdata", "/home/admin", "/root/automation-server",
        "/root/x/y", "/run/user/1000/as",
    ],
)  # fmt: skip
@pytest.mark.parametrize("option", ["--prefix", "--data-dir"])
def test_home_directories_are_refused(tmp_path: Path, option: str, path: str) -> None:
    result = check_dir(tmp_path, option, path)
    assert result.returncode == 1 and "ok" not in result.stdout, result.stdout
    assert option in result.stderr
    if path.startswith(("/home", "/root")):
        assert "ProtectHome" in result.stderr


@pytest.mark.parametrize(
    "path", ["/opt/automation-server", "/srv/automation-server", "/var/lib/automation-server", "/data/as"]
)
def test_dedicated_directories_are_accepted(tmp_path: Path, path: str) -> None:
    result = check_dir(tmp_path, "--prefix", path)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stderr


@pytest.mark.parametrize("path", ["/opt", "/var/lib", "/tmp/as", "/etc/as", "relative/dir", "/opt/../home/x"])
def test_system_and_malformed_directories_are_still_refused(tmp_path: Path, path: str) -> None:
    assert check_dir(tmp_path, "--data-dir", path).returncode == 1


# =========================================================================== health probe (F56)
class _Handler(BaseHTTPRequestHandler):
    status = 200

    def do_GET(self) -> None:
        self.send_response(self.status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # quiet
        pass


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def http_server(port: int, status: int, *, delay: float = 0.0) -> Iterator[None]:
    """Answer every GET on 127.0.0.1:port with ``status``, starting after ``delay`` seconds."""
    handler = type("Handler", (_Handler,), {"status": status})
    ready = threading.Event()
    holder: dict[str, ThreadingHTTPServer] = {}

    def serve() -> None:
        time.sleep(delay)
        server = ThreadingHTTPServer(("127.0.0.1", port), handler)
        holder["server"] = server
        ready.set()
        server.serve_forever(poll_interval=0.05)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield
    finally:
        ready.wait(timeout=delay + 5)
        if "server" in holder:
            holder["server"].shutdown()
            holder["server"].server_close()
        thread.join(timeout=5)


def run_start_service(tmp_path: Path, fake_bin: Path, port: int) -> subprocess.CompletedProcess[str]:
    prelude = f"START=1\nDATA_DIR={tmp_path}\nHEALTH_TIMEOUT_S=4"
    stub = f'server_address() {{ echo "127.0.0.1 {port}"; }}'
    script = write_harness(
        tmp_path, f"{stub}\nstart_service\necho finished", "log", "warn", "die", "start_service",
        prelude=prelude,
    )  # fmt: skip
    return subprocess.run(  # noqa: S603 - fixed argv: bash on a harness written by this test
        [str(BASH), str(script)],
        env=harness_env(tmp_path, fake_bin),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


needs_curl = pytest.mark.skipif(shutil.which("curl") is None, reason="curl is not installed")


@needs_curl
def test_probe_is_quiet_while_the_server_starts(tmp_path: Path, fake_bin: Path) -> None:
    port = free_port()
    with http_server(port, 200, delay=1.5):
        result = run_start_service(tmp_path, fake_bin, port)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert f"healthy: http://127.0.0.1:{port}/healthz" in output and "finished" in result.stdout
    assert "curl:" not in output, "connection errors before the port is bound are expected noise"
    assert systemctl_calls(tmp_path) == [f"restart {UNIT}"]


@needs_curl
def test_probe_explains_an_allowed_hosts_refusal(tmp_path: Path, fake_bin: Path) -> None:
    port = free_port()
    with http_server(port, 400):
        result = run_start_service(tmp_path, fake_bin, port)
    assert result.returncode == 0, result.stderr
    assert "allowed_hosts" in result.stderr and "127.0.0.1" in result.stderr
    assert "healthy" not in result.stdout and "finished" in result.stdout


@needs_curl
def test_probe_fails_the_run_when_the_server_never_answers(tmp_path: Path, fake_bin: Path) -> None:
    result = run_start_service(tmp_path, fake_bin, free_port())
    assert result.returncode != 0 and "finished" not in result.stdout
    assert "curl: (7)" in result.stderr, "the last connection error is shown once"
    assert result.stderr.count("curl:") == 1
    assert f"journalctl -u {UNIT}" in result.stderr
    assert f"--no-pager --lines=20 status {UNIT}" in systemctl_calls(tmp_path)
