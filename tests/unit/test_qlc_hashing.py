"""QLC+ OSC path hashing (CRC-16/X-25 as QLC+ 4.14.4 computes it)."""

from __future__ import annotations

import pytest

from automation_server.drivers.qlcplus.hashing import qlc_osc_channel, qlc_ui_channel


def test_crc16_x25_check_value() -> None:
    assert qlc_osc_channel("123456789") == 0x906E


@pytest.mark.parametrize(
    ("path", "raw"),
    [
        ("/show/look/gym-full", 11358),
        ("/show/look/gym-half", 52146),
        ("/show/look/gym-game", 21000),
        ("/show/look/gym-off", 30635),
        ("/gym/master", 51371),
    ],
)
def test_seed_paths(path: str, raw: int) -> None:
    assert qlc_osc_channel(path) == raw
    assert qlc_ui_channel(path) == raw + 1
