"""Settings precedence (init > env > config.toml > defaults) and data-dir resolution."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from automation_server.settings import Settings, resolve_data_dir


def write_config(data_dir: Path, text: str) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "config.toml").write_text(text, encoding="utf-8")


def test_defaults_without_config(tmp_path: Path) -> None:
    s = Settings(data_dir=tmp_path)
    assert s.server.port == 8000
    assert s.server.https is False
    assert s.brand.product_name == "Control Panel"
    assert s.security.admin_cidrs == []
    assert s.db_path == tmp_path / "app.db"
    assert s.secrets_dir == tmp_path / "secrets"
    assert s.seed_path == tmp_path / "seed.toml"


def test_toml_overrides_defaults(tmp_path: Path) -> None:
    write_config(tmp_path, '[server]\nport = 9001\n[brand]\nproduct_name = "Gym"\naccent = "#AABBCC"\n')
    s = Settings(data_dir=tmp_path)
    assert s.server.port == 9001
    assert s.brand.product_name == "Gym"
    assert s.brand.accent == "#aabbcc"


def test_env_beats_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config(tmp_path, "[server]\nport = 9001\n")
    monkeypatch.setenv("AUTOMATION_SERVER__PORT", "9100")
    assert Settings(data_dir=tmp_path).server.port == 9100


def test_init_beats_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTOMATION_SERVER__PORT", "9100")
    assert Settings(data_dir=tmp_path, server={"port": 9200}).server.port == 9200


def test_nested_init_merges_with_toml(tmp_path: Path) -> None:
    write_config(tmp_path, '[server]\nport = 9001\nallowed_hosts = ["a.local"]\n')
    s = Settings(data_dir=tmp_path, server={"allowed_hosts": ["b.local"]})
    assert s.server.port == 9001
    assert s.server.allowed_hosts == ["b.local"]


def test_data_dir_from_env_reads_its_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config(tmp_path, "[server]\nport = 9333\n")
    monkeypatch.setenv("AUTOMATION_DATA_DIR", str(tmp_path))
    s = Settings()
    assert s.data_dir == tmp_path.resolve()
    assert s.server.port == 9333


def test_data_dir_resolution_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert resolve_data_dir() == (tmp_path / "instance").resolve()
    monkeypatch.setenv("STATE_DIRECTORY", f"{tmp_path / 'state'}:{tmp_path / 'other'}")
    assert resolve_data_dir() == (tmp_path / "state").resolve()
    monkeypatch.setenv("AUTOMATION_DATA_DIR", str(tmp_path / "env"))
    assert resolve_data_dir() == (tmp_path / "env").resolve()
    assert resolve_data_dir(tmp_path / "explicit") == (tmp_path / "explicit").resolve()


def test_toml_cannot_move_the_data_dir(tmp_path: Path) -> None:
    write_config(tmp_path, f'data_dir = "{tmp_path / "elsewhere"}"\n')
    assert Settings(data_dir=tmp_path).data_dir == tmp_path.resolve()


@pytest.mark.parametrize(
    "config",
    [
        "[server]\nport = 0\n",
        "[server]\nunknown = 1\n",
        '[brand]\naccent = "red"\n',
        '[brand]\naccent = "#12345"\n',
        '[brand]\nfont_family = "Inter; } body { display:none"\n',
        '[brand]\nlogo = "../../etc/passwd"\n',
        '[brand]\nlogo = "secrets/session_key"\n',  # asset paths live under brand/
        '[brand]\nfavicon = "app.db"\n',
        '[brand]\nfont_files = ["brand/../secrets/pin_pepper"]\n',
        '[security]\nadmin_cidrs = ["not-a-network"]\n',
        "[security]\npassword_min_length = 8\n",  # below the NIST minimum
        "[security]\nhard_disable_after = 10\n",  # anyone on the LAN could disable an account in a minute
        '[security]\npair_cidrs = ["not-a-network"]\n',
        '[server]\nallowed_hosts = ["*"]\n',  # disables the DNS-rebinding defence
        '[server]\ntrusted_origins = ["null"]\n',
        '[server]\ntrusted_origins = ["*"]\n',
        '[server]\ntrusted_origins = ["control.local"]\n',
        '[server]\nproxy_headers = true\nforwarded_allow_ips = "*"\n',
        "[server]\nproxy_headers = true\n",  # needs forwarded_allow_ips
        "[server]\ndev_api_docs = true\n",  # never implemented (Wave 4 F53): fail loudly, not silently
        "[nonsense]\nx = 1\n",
    ],
)
def test_bad_config_fails(tmp_path: Path, config: str) -> None:
    write_config(tmp_path, config)
    with pytest.raises(ValidationError):
        Settings(data_dir=tmp_path)


def test_hardening_settings_accept_sane_values(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        '[server]\nallowed_hosts = ["control.local", "*.av.lan"]\n'
        'trusted_origins = ["http://control.local:8000/", "https://[::1]:8443"]\n'
        'proxy_headers = true\nforwarded_allow_ips = "10.0.0.2"\n'
        '[brand]\nlogo = "brand/logo.svg"\nfont_files = ["brand/fonts/brand.woff2"]\n',
    )
    s = Settings(data_dir=tmp_path)
    assert s.server.trusted_origins == ["http://control.local:8000", "https://[::1]:8443"]
    assert s.brand.logo == "brand/logo.svg"


def test_admin_cidrs_are_normalized(tmp_path: Path) -> None:
    write_config(tmp_path, '[security]\nadmin_cidrs = ["192.0.2.7/24", "192.168.1.5"]\n')
    assert Settings(data_dir=tmp_path).security.admin_cidrs == ["192.0.2.0/24", "192.168.1.5/32"]


def test_pair_cidrs_are_normalized(tmp_path: Path) -> None:
    assert Settings(data_dir=tmp_path).security.pair_cidrs == []  # any address may pair by default
    write_config(tmp_path, '[security]\npair_cidrs = ["198.51.100.9/24", "fd00::17"]\n')
    assert Settings(data_dir=tmp_path).security.pair_cidrs == ["198.51.100.0/24", "fd00::17/128"]


def test_examples_configs_are_valid() -> None:
    root = Path(__file__).resolve().parents[2] / "examples"
    for name in ("demo", "sample-site"):
        s = Settings(data_dir=root / name)
        assert s.brand.product_name
