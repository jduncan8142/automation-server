"""SecretStore: permissions, ensure(), references, setup token."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from automation_server.auth.secrets import InsecureSecrets, InvalidSecretRef, SecretNotFound, SecretStore


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_ensure_creates_keys_with_tight_permissions(tmp_path: Path) -> None:
    store = SecretStore(tmp_path / "secrets")
    store.ensure()
    assert mode(store.directory) == 0o700
    for name in ("session_key", "pin_pepper"):
        assert mode(store.directory / name) == 0o600
    key, pepper = store.session_key, store.pin_pepper
    assert len(key) >= 40 and isinstance(pepper, bytes)
    store.ensure()  # idempotent: keys never rotate silently
    assert store.session_key == key and store.pin_pepper == pepper


def test_ensure_tightens_existing_permissions(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"
    directory.mkdir(mode=0o755)
    (directory / "session_key").write_text("k\n")
    (directory / "session_key").chmod(0o644)
    store = SecretStore(directory)
    store.ensure()
    assert mode(directory) == 0o700
    assert mode(directory / "session_key") == 0o600
    assert store.session_key == "k"


def test_write_read_delete(tmp_path: Path) -> None:
    store = SecretStore(tmp_path / "s")
    path = store.write("qlc_web_password", "s3cret")
    assert mode(path) == 0o600 and path.read_text() == "s3cret\n"
    assert store.read("qlc_web_password") == "s3cret"
    assert store.exists("qlc_web_password")
    assert store.delete("qlc_web_password") and not store.delete("qlc_web_password")
    assert store.read("qlc_web_password") is None
    with pytest.raises(ValueError):
        store.write("multi", "a\nb")


@pytest.mark.parametrize("name", ["../escape", "a/b", ".hidden", "", "x" * 101, "sp ace"])
def test_names_cannot_escape(tmp_path: Path, name: str) -> None:
    with pytest.raises(InvalidSecretRef):
        SecretStore(tmp_path).read(name)


def test_resolve_references(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SecretStore(tmp_path)
    store.write("qlc_web_password", "pw")
    assert store.resolve("file:qlc_web_password") == "pw"
    monkeypatch.setenv("AUTOMATION_SECRET_QLC_PW", "from-env")
    assert store.resolve("env:AUTOMATION_SECRET_QLC_PW") == "from-env"
    with pytest.raises(SecretNotFound):
        store.resolve("file:missing")
    with pytest.raises(SecretNotFound):
        store.resolve("env:AUTOMATION_SECRET_NOT_SET_ANYWHERE")
    for bad in ("plain", "vault:x", "env:1BAD", "file:../x"):
        with pytest.raises(InvalidSecretRef):
            store.resolve(bad)


def test_device_references_cannot_reach_internal_secrets_or_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SecretStore(tmp_path / "secrets")
    store.ensure()
    store.create_setup_token()
    for name in ("session_key", "pin_pepper", "setup_token"):
        with pytest.raises(InvalidSecretRef, match="internal secret"):
            store.resolve(f"file:{name}")
    monkeypatch.setenv("QLC_PW", "x")
    for ref in ("env:HOME", "env:PATH", "env:QLC_PW", "env:AUTOMATION_SECRET_"):
        with pytest.raises(InvalidSecretRef):
            store.resolve(ref)


def test_ensure_tightens_every_file_and_verifies(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"
    directory.mkdir(mode=0o755)
    (directory / "qlc_web_password").write_text("pw\n")
    (directory / "qlc_web_password").chmod(0o644)
    store = SecretStore(directory)
    store.ensure()
    assert mode(directory / "qlc_web_password") == 0o600
    assert store.verify() == []
    assert store.modes()["secrets/"] == "0700" and store.modes()["qlc_web_password"] == "0600"


def test_ensure_refuses_what_it_cannot_fix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SecretStore(tmp_path / "secrets")
    store.ensure()
    (store.directory / "qlc_web_password").write_text("pw\n")
    (store.directory / "qlc_web_password").chmod(0o644)
    monkeypatch.setattr(
        "automation_server.auth.secrets._chmod", lambda path, mode: None
    )  # e.g. not the owner
    with pytest.raises(InsecureSecrets, match="qlc_web_password is mode 0644"):
        store.ensure()
    (store.directory / "link").symlink_to(tmp_path)
    assert any("symlink" in problem for problem in store.verify())
    monkeypatch.setattr("automation_server.auth.secrets.os.geteuid", lambda: 12345)
    assert any("owned by uid" in problem for problem in store.verify())


def test_setup_token_lifecycle(tmp_path: Path) -> None:
    store = SecretStore(tmp_path)
    assert store.setup_token() is None and not store.verify_setup_token("x")
    token = store.create_setup_token()
    assert store.verify_setup_token(token) and store.verify_setup_token(f" {token}\n")
    assert not store.verify_setup_token(token + "x") and not store.verify_setup_token("")
    assert store.consume_setup_token()
    assert not store.verify_setup_token(token)
