"""CLI commands that work in Wave 1: init, check, seed import/export, users, PIN."""

from __future__ import annotations

import io
import re
import shutil
import sqlite3
import stat
import tomllib
from contextlib import closing
from pathlib import Path

import pytest

from automation_server.cli import main

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
PASSWORD = "correct horse battery staple"


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def feed(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(text))


@pytest.fixture
def instance(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    data_dir = tmp_path / "inst"
    code, out, _ = run(capsys, "--data-dir", str(data_dir), "init", "--from", str(EXAMPLES / "sample-site"))
    assert code == 0, out
    return data_dir


def test_init_from_instance_pack(instance: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert (instance / "config.toml").exists() and (instance / "seed.toml").exists()
    assert (instance / "brand").is_dir() and not (instance / "brand" / "README.md").exists()
    assert stat.S_IMODE((instance / "secrets").stat().st_mode) == 0o700
    assert stat.S_IMODE(instance.stat().st_mode) == 0o700
    assert (instance / "app.db").exists()
    assert stat.S_IMODE((instance / "app.db").stat().st_mode) == 0o600
    # re-running is safe and does not re-import or overwrite
    code, out, _ = run(capsys, "--data-dir", str(instance), "init", "--from", str(EXAMPLES / "sample-site"))
    assert code == 0 and "seed imported" not in out


def test_init_without_pack_writes_default_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "--data-dir", str(tmp_path / "bare"), "init")
    assert code == 0 and "user create" in out
    config = tomllib.loads((tmp_path / "bare" / "config.toml").read_text())
    assert config["brand"]["product_name"] == "Control Panel"


def test_check(instance: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, out, _ = run(capsys, "--data-dir", str(instance), "check")
    assert code == 0 and "check: ok" in out and "10 controls" in out
    bad = tmp_path / "bad.toml"
    bad.write_text('[[controls]]\nid = "x"\nkind = "level"\nlabel = "X"\n')
    code, _, err = run(capsys, "--data-dir", str(instance), "check", "--seed", str(bad))
    assert code == 1 and "command binding" in err


def test_bad_config_exit_code(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "config.toml").write_text("[server]\nport = -1\n")
    code, _, err = run(capsys, "--data-dir", str(tmp_path), "check")
    assert code == 2 and "invalid configuration" in err


@pytest.mark.parametrize("command", [["check"], ["serve"], ["user", "list"]])
def test_config_syntax_error_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    (tmp_path / "config.toml").write_text("[server\nport = 1\n")
    code, _, err = run(capsys, "--data-dir", str(tmp_path), *command)
    assert code == 2 and "invalid configuration" in err


def test_malformed_nested_env_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AUTOMATION_SECURITY__ADMIN_CIDRS", "10.0.0.0/8")  # not JSON
    code, _, err = run(capsys, "--data-dir", str(tmp_path), "check")
    assert code == 2 and "invalid configuration" in err


def test_init_copies_only_brand_assets(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pack = tmp_path / "pack"
    (pack / "brand" / "fonts").mkdir(parents=True)
    (pack / "brand" / "logo.svg").write_text("<svg/>")
    (pack / "brand" / "fonts" / "brand.woff2").write_bytes(b"wOF2")
    (pack / "brand" / "notes.txt").write_text("internal")
    (pack / "brand" / "README.md").write_text("docs")
    secret = tmp_path / "id_ed25519"
    secret.write_text("PRIVATE")
    (pack / "brand" / "evil.svg").symlink_to(secret)
    code, out, err = run(capsys, "--data-dir", str(tmp_path / "inst"), "init", "--from", str(pack))
    assert code == 0, out
    brand = tmp_path / "inst" / "brand"
    assert (brand / "logo.svg").exists() and (brand / "fonts" / "brand.woff2").exists()
    assert not (brand / "evil.svg").exists() and not (brand / "notes.txt").exists()
    assert not (brand / "README.md").exists()
    assert "skipped brand/evil.svg" in err and "skipped brand/notes.txt" in err
    assert "secrets/ 0700" in out and "session_key 0600" in out


def test_check_and_export_report_an_unreadable_site(
    instance: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(sqlite3.connect(instance / "app.db")) as conn, conn:
        conn.execute("UPDATE panels SET allowed_cidrs = '[\"not-a-network\"]'")
    for command in (["check"], ["seed", "export"]):
        code, _, err = run(capsys, "--data-dir", str(instance), *command)
        assert code == 1 and "stored site configuration is invalid" in err, command


def test_check_reports_a_dangling_reassert_reference(
    instance: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(sqlite3.connect(instance / "app.db")) as conn, conn:
        conn.execute(
            "UPDATE controls SET params = '{\"reassert_on\":[\"gone\"]}' WHERE id = 'gym.brightness'"
        )
    code, out, _ = run(capsys, "--data-dir", str(instance), "check")
    assert code == 1 and "reassert_on refers to unknown device 'gone'" in out


def test_seed_export_and_import(instance: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, out, _ = run(capsys, "--data-dir", str(instance), "seed", "export")
    assert code == 0 and tomllib.loads(out)["panels"][0]["slug"] == "gym"
    target = tmp_path / "exported.toml"
    assert run(capsys, "--data-dir", str(instance), "seed", "export", str(target))[0] == 0
    code, _, err = run(capsys, "--data-dir", str(instance), "seed", "import", str(target))
    assert code == 1 and "--replace" in err
    code, out, _ = run(
        capsys,
        "--data-dir",
        str(instance),
        "seed",
        "import",
        "--replace",
        str(EXAMPLES / "demo" / "seed.toml"),
    )
    assert code == 0 and "imported 2 devices" in out


def test_user_lifecycle(
    instance: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    feed(monkeypatch, "short\n")
    code, _, err = run(
        capsys, "--data-dir", str(instance), "user", "create", "alice", "--role", "admin", "--password-stdin"
    )
    assert code == 1 and "at least 15" in err
    (instance / "secrets" / "setup_token").write_text("tok\n")
    feed(monkeypatch, PASSWORD + "\n")
    code, out, _ = run(
        capsys, "--data-dir", str(instance), "user", "create", "Alice", "--role", "admin", "--password-stdin"
    )
    assert code == 0 and "created admin 'alice'" in out
    assert not (instance / "secrets" / "setup_token").exists() and "setup token removed" in out
    feed(monkeypatch, PASSWORD + "\n")
    code, _, err = run(capsys, "--data-dir", str(instance), "user", "create", "alice", "--password-stdin")
    assert code == 1 and "already exists" in err
    code, out, _ = run(capsys, "--data-dir", str(instance), "user", "list")
    assert code == 0 and "alice" in out and "admin" in out
    feed(monkeypatch, PASSWORD + " v2\n")
    assert run(capsys, "--data-dir", str(instance), "user", "passwd", "alice", "--password-stdin")[0] == 0
    assert run(capsys, "--data-dir", str(instance), "user", "disable", "alice")[0] == 0
    assert run(capsys, "--data-dir", str(instance), "user", "unlock", "alice")[0] == 0
    code, _, err = run(capsys, "--data-dir", str(instance), "user", "unlock", "nobody")
    assert code == 1 and "no user" in err


def test_pin_set(instance: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    feed(monkeypatch, "1234\n")
    code, _, err = run(capsys, "--data-dir", str(instance), "pin", "set", "--pin-stdin")
    assert code == 1 and "exactly 6 digits" in err
    feed(monkeypatch, "246810\n")
    code, out, _ = run(capsys, "--data-dir", str(instance), "pin", "set", "--pin-stdin")
    assert code == 0 and "the site" in out
    feed(monkeypatch, "135790\n")
    assert run(capsys, "--data-dir", str(instance), "pin", "set", "--panel", "gym", "--pin-stdin")[0] == 0
    feed(monkeypatch, "135790\n")
    assert run(capsys, "--data-dir", str(instance), "pin", "set", "--panel", "nope", "--pin-stdin")[0] == 1


def _audit_rows(instance: Path) -> list[tuple[str, str, str | None, str]]:
    with closing(sqlite3.connect(instance / "app.db")) as conn:
        return conn.execute(
            "SELECT action, actor_type, target, actor_id FROM audit_log ORDER BY id"
        ).fetchall()


def test_cli_changes_are_audited_like_the_web(
    instance: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wave 4 F06: a PIN rotation, password reset, unlock, disable, pairing code or seed import done
    over SSH shows in Admin → Audit, with the web's action codes and targets."""
    monkeypatch.setenv("SUDO_USER", "jason")
    feed(monkeypatch, PASSWORD + "\n")
    assert run(capsys, "--data-dir", str(instance), "user", "create", "alice", "--password-stdin")[0] == 0
    feed(monkeypatch, PASSWORD + " v2\n")
    assert run(capsys, "--data-dir", str(instance), "user", "passwd", "alice", "--password-stdin")[0] == 0
    assert run(capsys, "--data-dir", str(instance), "user", "unlock", "alice")[0] == 0
    assert run(capsys, "--data-dir", str(instance), "user", "disable", "alice")[0] == 0
    feed(monkeypatch, "246810\n")
    code, out, _ = run(capsys, "--data-dir", str(instance), "pin", "set", "--pin-stdin")
    assert code == 0 and "stay unlocked" in out  # says what it cannot do to a running server
    feed(monkeypatch, "135790\n")
    assert run(capsys, "--data-dir", str(instance), "pin", "set", "--panel", "gym", "--pin-stdin")[0] == 0
    assert run(capsys, "--data-dir", str(instance), "panel", "pair-code", "gym")[0] == 0
    seed = EXAMPLES / "sample-site" / "seed.toml"
    assert run(capsys, "--data-dir", str(instance), "seed", "import", "--replace", str(seed))[0] == 0
    rows = _audit_rows(instance)
    assert [(a, t) for a, _type, t, _who in rows] == [
        ("user_created", "alice"),
        ("user_password_reset", "alice"),
        ("user_unlocked", "alice"),
        ("user_disabled", "alice"),
        ("pin_changed", "site"),
        ("pin_changed", "panel:gym"),
        ("pairing_code_issued", "panel:gym"),
        ("seed_imported", "site"),
    ]
    assert {(t, who) for _a, t, _target, who in rows} == {("system", "cli:jason")}


def test_cli_uses_the_web_rules_for_usernames_passwords_and_pins(
    instance: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wave 4 F06: the CLI used to skip the username rule, the brand-word password screen and the
    guessable-PIN refusal that /setup, Admin → Users and Admin → Security apply."""
    for name in ("bob@10.0.0.5", "Ann  Smith!", "_under"):
        feed(monkeypatch, PASSWORD + "\n")
        code, _, err = run(capsys, "--data-dir", str(instance), "user", "create", name, "--password-stdin")
        assert code == 2 and "username" in err, name
    feed(monkeypatch, "RiversideControl2026 Hall!\n")  # built from the product and org names
    code, _, err = run(capsys, "--data-dir", str(instance), "user", "create", "x", "--password-stdin")
    assert code == 1 and "password" in err.lower(), err
    feed(monkeypatch, "123456\n")
    code, _, err = run(capsys, "--data-dir", str(instance), "pin", "set", "--pin-stdin")
    assert code == 1 and "Too easy to guess" in err
    feed(monkeypatch, "000000\n")
    assert run(capsys, "--data-dir", str(instance), "pin", "set", "--pin-stdin")[0] == 1
    assert _audit_rows(instance) == []  # nothing changed, nothing audited


def test_panel_pair_code(instance: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Pairing codes landed with Wave 2 ticket D (previously "not available")."""
    code, out, _ = run(capsys, "--data-dir", str(instance), "panel", "pair-code", "gym")
    assert code == 0 and re.search(r"Pairing code for 'gym': \d{6}\b", out)
    code, _, err = run(capsys, "--data-dir", str(instance), "panel", "pair-code", "nope")
    assert code == 1 and "no panel" in err


# Both commands that used to fail with "not available" now work: `panel pair-code` is covered by
# test_panel_pair_code (Wave 2 ticket D) and `simulate x32` by
# tests/drivers/test_x32_simulator.py::test_cli_simulate_x32_answers_info (Wave 2 ticket A).


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        main(["--version"])
    assert info.value.code == 0
    assert "automation-server 0.1.0" in capsys.readouterr().out


def test_a_database_newer_than_the_code_is_a_one_line_error(
    instance: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wave 4 F54: after a code rollback across a migration every command (and ``serve``, before
    uvicorn starts) says so in one line, in the words the operations runbook tells operators to look
    for, and never touches the file."""
    import hashlib

    from automation_server.db.migrations import SCHEMA_VERSION

    newer = SCHEMA_VERSION + 1
    with closing(sqlite3.connect(instance / "app.db")) as conn:
        conn.execute(f"PRAGMA user_version = {newer}")
    digest = hashlib.sha256((instance / "app.db").read_bytes()).hexdigest()

    def no_uvicorn(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("uvicorn must not start")

    monkeypatch.setattr("uvicorn.run", no_uvicorn)
    for command in (["user", "list"], ["init"], ["seed", "export"], ["check"], ["serve"]):
        code, _, err = run(capsys, "--data-dir", str(instance), *command)
        assert code == 1, (command, err)
        expected = f"error: database schema is v{newer}, this server expects v{SCHEMA_VERSION}"
        assert err.startswith(expected), (command, err)
        assert len(err.strip().splitlines()) == 1, (command, err)
    assert hashlib.sha256((instance / "app.db").read_bytes()).hexdigest() == digest


def test_seed_file_errors_name_the_absolute_path(
    instance: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wave 4 F55: the installed wrapper runs the CLI as the service user from ``/``, so a relative
    FILE lands somewhere unexpected. Errors name the absolute path (and why), never a traceback."""
    import os

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root can write anywhere")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    monkeypatch.chdir(locked)
    try:
        code, _, err = run(capsys, "--data-dir", str(instance), "seed", "export", "site.toml")
        assert code == 1 and err.startswith(f"error: cannot write {locked / 'site.toml'}: "), err
        assert "absolute path" in err and "seed export > FILE" in err
        code, _, err = run(capsys, "--data-dir", str(instance), "seed", "import", "missing.toml")
        assert code == 1 and err.startswith(f"error: cannot read {locked / 'missing.toml'}: "), err
        code, _, err = run(capsys, "--data-dir", str(instance), "check", "--seed", "missing.toml")
        assert code == 1 and err.startswith(f"error: cannot read {locked / 'missing.toml'}: "), err
        code, _, err = run(capsys, "--data-dir", str(instance), "seed", "export", str(tmp_path / "out.toml"))
        assert code == 0 and (tmp_path / "out.toml").exists()
    finally:
        locked.chmod(0o700)


def test_simulate_options_from_a_seed(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """Wave 4 F30: ``--seed`` gives the QLC+ simulators the site's function names and Solo Frames;
    options that do not apply to a simulator are refused instead of ignored."""
    from automation_server.cli import _simulate_kwargs, build_parser

    seed = str(EXAMPLES / "sample-site" / "seed.toml")
    ws = _simulate_kwargs(build_parser().parse_args(["simulate", "qlcplus-ws", "--seed", seed]))
    assert ws["functions"] == {0: "Gym Full", 1: "Gym Half", 2: "Gym Game", 3: "Gym Off"}
    assert ws["types"] == {} and ws["username"] == "automation"
    osc = _simulate_kwargs(build_parser().parse_args(["simulate", "qlcplus-osc", "--seed", seed]))
    assert osc["solo_frames"][0][0] == "/show/look/gym-full"
    password = tmp_path / "pw"
    password.write_text("s3cret\n")
    linked = _simulate_kwargs(
        build_parser().parse_args(
            ["simulate", "qlcplus", "--seed", seed, "--ws-port", "9998", "--password-file", str(password)]
        )
    )
    assert linked["password"] == "s3cret" and linked["ws_port"] == 9998
    assert linked["show"].gm_paths == {"/gym/master"}
    for argv in (
        ["simulate", "x32", "--seed", seed],
        ["simulate", "qlcplus-osc", "--password-file", str(password)],
        ["simulate", "qlcplus", "--port", "1"],
    ):
        code, _, err = run(capsys, *argv)
        assert code == 2 and "does not apply" in err, argv
    code, _, err = run(capsys, "simulate", "qlcplus", "--seed", str(EXAMPLES / "demo" / "seed.toml"))
    assert code == 2 and "no qlcplus.osc or qlcplus.ws device" in err


@pytest.mark.parametrize(
    "argv",
    [
        ["init", "--data-dir", "{dir}", "--from", "{pack}"],  # the order examples/ and docs once showed
        ["--data-dir", "{dir}", "init", "--from", "{pack}"],
    ],
    ids=["after-command", "before-command"],
)
def test_data_dir_is_accepted_before_or_after_the_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    data_dir = tmp_path / "inst"
    args = [a.format(dir=data_dir, pack=EXAMPLES / "demo") for a in argv]
    code, out, err = run(capsys, *args)
    assert code == 0, err
    assert f"Data directory: {data_dir}" in out and (data_dir / "app.db").exists()
    code, out, _ = run(capsys, "seed", "export", "--data-dir", str(data_dir))  # nested subcommand
    assert code == 0 and "[devices." in out


def _pack_with(tmp_path: Path, edits: dict[str, str]) -> Path:
    """A copy of the site pack whose config.toml has the lines starting with each key replaced."""
    pack = tmp_path / "pack"
    shutil.copytree(EXAMPLES / "sample-site", pack)
    config = pack / "config.toml"
    text = config.read_text(encoding="utf-8")
    for prefix, line in edits.items():
        text, count = re.subn(rf"(?m)^{re.escape(prefix)}.*$", line, text)
        assert count == 1, prefix
    config.write_text(text, encoding="utf-8")
    return pack


OPEN_ADMIN = "served over plain HTTP"
NO_CIDRS = {"admin_cidrs =": "admin_cidrs = []"}


@pytest.mark.parametrize(
    ("edits", "warned"),
    [
        ({}, False),  # the site pack as shipped restricts the admin networks
        (NO_CIDRS, True),
        ({**NO_CIDRS, "https =": "https = true"}, False),
        ({**NO_CIDRS, "host =": 'host = "127.0.0.1"'}, False),
    ],
    ids=["shipped", "no-admin-cidrs", "https", "loopback"],
)
def test_check_warns_about_an_unrestricted_admin_console_on_plain_http(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], edits: dict[str, str], warned: bool
) -> None:
    pack = _pack_with(tmp_path, edits)
    data_dir = tmp_path / "inst"
    assert run(capsys, "--data-dir", str(data_dir), "init", "--from", str(pack))[0] == 0
    code, out, _ = run(capsys, "--data-dir", str(data_dir), "check")
    assert code == 0 and "check: ok" in out
    assert (OPEN_ADMIN in out) is warned, out
    if warned:
        assert "admin_cidrs" in out


@pytest.mark.parametrize("pack", sorted(p.parent.name for p in EXAMPLES.glob("*/config.toml")))
def test_example_packs_do_not_leave_the_admin_console_open(tmp_path: Path, pack: str) -> None:
    """A pack that listens beyond loopback on plain HTTP ships with admin networks set (EDIT ME), so
    admin passwords stay off shared Wi-Fi from the first start (docs/runbooks/install-server.md)."""
    from automation_server.cli import _config_warnings
    from automation_server.settings import Settings

    shutil.copyfile(EXAMPLES / pack / "config.toml", tmp_path / "config.toml")
    assert _config_warnings(Settings(data_dir=tmp_path)) == []
