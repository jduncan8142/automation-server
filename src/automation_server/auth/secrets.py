"""Instance secrets under ``<data_dir>/secrets/`` (architecture §8.1, §9).

The directory is mode 0700 and every file 0600. Files hold one value each (a trailing newline is
ignored, so hand-edited files work):

- ``session_key`` — signs the session cookie (created by :meth:`SecretStore.ensure`); the key for
  remembered-device tags and masked unknown usernames (:attr:`SecretStore.login_key`) is derived from it;
- ``pin_pepper`` — HMAC key for PIN hashing, kept apart from the DB (created by ``ensure``); the key
  for stored pairing-code hashes (:attr:`SecretStore.pairing_code_key`) is derived from it;
- ``setup_token`` — one-time first-run token for ``/setup`` (created only while there are no users);
- device secrets such as ``qlc_web_password``, referenced from device rows as ``file:<name>``.

Device rows may also reference environment variables with ``env:AUTOMATION_SECRET_<NAME>``. A device
reference can never resolve the internal secrets above (``session_key``, ``pin_pepper``,
``setup_token``) or an arbitrary environment variable: device rows are editable data and a resolved
secret is sent to whatever host the device config names. Secret *values* never go into the database
or seed files.

:meth:`SecretStore.ensure` creates and tightens everything, then **verifies** owner and modes and
raises :class:`InsecureSecrets` when the directory or a file is group/other-accessible or owned by
another account (for example after running ``init`` as root), so the server refuses to start instead
of running with readable keys.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import os
import re
import secrets
import stat
from pathlib import Path
from typing import Final

from automation_server.core.model import ENV_SECRET_PREFIX, RESERVED_SECRET_NAMES

__all__ = ["InsecureSecrets", "InvalidSecretRef", "SecretNotFound", "SecretStore"]

NAME_RE: Final = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")
ENV_RE: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")
DIR_MODE: Final = 0o700
FILE_MODE: Final = 0o600


class InvalidSecretRef(ValueError):
    """A secret reference or name is malformed (must be ``file:<name>`` or ``env:<NAME>``)."""


class SecretNotFound(LookupError):
    """A referenced secret file or environment variable does not exist (or is empty)."""


class InsecureSecrets(RuntimeError):
    """The secrets directory or a file in it is readable by others or owned by another account."""


class SecretStore:
    """Reads and writes the files in the secrets directory."""

    SESSION_KEY: Final = "session_key"
    PIN_PEPPER: Final = "pin_pepper"
    SETUP_TOKEN: Final = "setup_token"  # noqa: S105 - a file name, not a secret

    def __init__(self, directory: Path | str) -> None:
        self.directory = Path(directory)

    def __repr__(self) -> str:
        return f"<SecretStore {self.directory}>"

    # ------------------------------------------------------------------ lifecycle
    def ensure(self) -> None:
        """Create the directory (0700) and the ``session_key``/``pin_pepper`` files if missing.

        Tightens the directory and **every** regular file in it (hand-made device secrets included),
        then verifies the result. Raises :class:`InsecureSecrets` when that did not work.
        """
        self.directory.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
        _chmod(self.directory, DIR_MODE)
        for name in (self.SESSION_KEY, self.PIN_PEPPER):
            if not self._path(name).exists():
                self.write(name, secrets.token_urlsafe(48))
        for path in self.directory.iterdir():
            if path.is_symlink():
                continue
            if path.is_file():
                _chmod(path, FILE_MODE)
            elif path.is_dir():
                _chmod(path, DIR_MODE)
        if problems := self.verify():
            raise InsecureSecrets(
                f"refusing to use {self.directory}: {'; '.join(problems)} "
                "(fix the owner/permissions, e.g. `chown -R <service user>` and `chmod -R go-rwx`)"
            )

    def verify(self) -> list[str]:
        """Problems with the directory and its files: group/other permission bits, another owner, or
        symlinks. Empty when everything is owner-only and owned by this process's user."""
        problems: list[str] = []
        uid = os.geteuid()
        entries = [self.directory, *sorted(self.directory.iterdir())] if self.directory.is_dir() else []
        for path in entries:
            st = path.lstat()
            label = "secrets/" if path == self.directory else path.name
            if stat.S_ISLNK(st.st_mode):
                problems.append(f"{label} is a symlink")
                continue
            if st.st_uid != uid:
                problems.append(f"{label} is owned by uid {st.st_uid}, not {uid}")
            if stat.S_IMODE(st.st_mode) & 0o077:
                problems.append(f"{label} is mode {stat.S_IMODE(st.st_mode):04o}")
        return problems

    def modes(self) -> dict[str, str]:
        """``name → octal mode`` of the directory and its files (``init`` prints these)."""
        if not self.directory.is_dir():
            return {}
        out = {"secrets/": f"{stat.S_IMODE(self.directory.stat().st_mode):04o}"}
        for path in sorted(self.directory.iterdir()):
            out[path.name] = f"{stat.S_IMODE(path.lstat().st_mode):04o}"
        return out

    # ------------------------------------------------------------------ well-known secrets
    @property
    def session_key(self) -> str:
        return self.require(self.SESSION_KEY)

    @property
    def pin_pepper(self) -> bytes:
        return self.require(self.PIN_PEPPER).encode("utf-8")

    @property
    def pairing_code_key(self) -> bytes:
        """Keys the stored pairing-code hashes (``auth.panels.PanelAuth(code_key=...)``), so a copy of
        the DB does not give away an outstanding code; derived from the PIN pepper (no extra file)."""
        return hmac.new(self.pin_pepper, b"automation-server/pairing-code-key", hashlib.sha256).digest()

    @property
    def login_key(self) -> bytes:
        """Keys the remembered-device tags and the masked names of unknown sign-in usernames
        (``auth.sessions.SessionService(key=...)``); derived from the session key (no extra file), so
        replacing ``session_key`` also forgets every remembered device."""
        return hmac.new(
            self.session_key.encode("utf-8"), b"automation-server/login-key", hashlib.sha256
        ).digest()

    # ------------------------------------------------------------------ generic access
    def read(self, name: str) -> str | None:
        """The secret's value, or None when the file does not exist."""
        path = self._path(name)
        try:
            value = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        return value.rstrip("\r\n")

    def require(self, name: str) -> str:
        value = self.read(name)
        if not value:
            raise SecretNotFound(f"secret {name!r} is missing from {self.directory}")
        return value

    def write(self, name: str, value: str) -> Path:
        """Atomically write a secret file with mode 0600 (replacing any existing file)."""
        if "\n" in value.rstrip("\n"):
            raise ValueError("secret values must be a single line")
        self.directory.mkdir(parents=True, exist_ok=True)
        _chmod(self.directory, DIR_MODE)
        path = self._path(name)
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(value.rstrip("\n") + "\n")
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()
            raise
        _chmod(path, FILE_MODE)
        return path

    def delete(self, name: str) -> bool:
        try:
            self._path(name).unlink()
        except FileNotFoundError:
            return False
        return True

    def exists(self, name: str) -> bool:
        return self._path(name).is_file()

    def resolve(self, ref: str) -> str:
        """Resolve a device secret reference (``file:<name>`` or ``env:AUTOMATION_SECRET_<NAME>``).

        Refuses the reserved internal secrets and environment variables without the prefix.
        """
        kind, sep, target = ref.partition(":")
        if not sep:
            raise InvalidSecretRef(
                f"secret reference {ref!r} must be 'file:<name>' or 'env:{ENV_SECRET_PREFIX}<NAME>'"
            )
        if kind == "file":
            if target in RESERVED_SECRET_NAMES:
                raise InvalidSecretRef(f"{target!r} is an internal secret; a device cannot reference it")
            value = self.read(target)
            if not value:
                raise SecretNotFound(f"secret file {target!r} is missing or empty in {self.directory}")
            return value
        if kind == "env":
            if (
                not ENV_RE.fullmatch(target)
                or not target.startswith(ENV_SECRET_PREFIX)
                or target == ENV_SECRET_PREFIX
            ):
                raise InvalidSecretRef(
                    f"invalid environment variable in {ref!r}: "
                    f"device secrets must use {ENV_SECRET_PREFIX}<NAME>"
                )
            value = os.environ.get(target)
            if not value:
                raise SecretNotFound(f"environment variable {target!r} is not set")
            return value
        raise InvalidSecretRef(f"unknown secret reference kind {kind!r} in {ref!r}")

    # ------------------------------------------------------------------ first-run setup token
    def create_setup_token(self) -> str:
        """Write a fresh one-time ``/setup`` token and return it."""
        token = secrets.token_urlsafe(24)
        self.write(self.SETUP_TOKEN, token)
        return token

    def setup_token(self) -> str | None:
        return self.read(self.SETUP_TOKEN) or None

    def setup_token_path(self) -> Path:
        return self._path(self.SETUP_TOKEN)

    def verify_setup_token(self, candidate: str) -> bool:
        """Constant-time comparison against the stored token (False when none exists)."""
        token = self.setup_token()
        if not token or not candidate:
            return False
        return hmac.compare_digest(token.encode("utf-8"), candidate.strip().encode("utf-8"))

    def consume_setup_token(self) -> bool:
        """Delete the setup token after a successful setup (the route then answers 404)."""
        return self.delete(self.SETUP_TOKEN)

    # ------------------------------------------------------------------ internals
    def _path(self, name: str) -> Path:
        if not NAME_RE.fullmatch(name):
            raise InvalidSecretRef(f"invalid secret name {name!r}")
        return self.directory / name


def _chmod(path: Path, mode: int) -> None:
    """Best effort; :meth:`SecretStore.verify` reports whatever could not be fixed."""
    try:
        if stat.S_IMODE(path.stat().st_mode) != mode:
            path.chmod(mode)
    except PermissionError:  # e.g. owned by root but readable by us: verify() will refuse it
        pass
