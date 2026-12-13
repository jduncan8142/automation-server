"""QLC+ OSC path → input channel number (architecture §5.4 "Admin helper"; QLC+ research §3).

QLC+ 4.14.4 maps every incoming OSC path to a 16-bit input channel with a nibble-table CRC-16
(the ISO 3309 / X.25 variant Qt's ``qChecksum`` uses; ``plugins/interfaces/utils.h``). The raw value is
what ``.qxi``/``.qxw`` files store; the QLC+ UI shows it **+1**. Multi-argument messages are split
into ``<path>_0``, ``<path>_1``, … before hashing. Collisions are possible (16 bits).

Verified against ``"123456789"`` → ``0x906E`` (the CRC-16/X-25 check value) and against published
QLC+ channel numbers for real look paths (the vectors live in ``tests/unit/test_qlc_hashing.py``).
"""

from __future__ import annotations

from typing import Final

__all__ = ["qlc_osc_channel", "qlc_ui_channel"]

_TABLE: Final = (
    0x0000, 0x1081, 0x2102, 0x3183, 0x4204, 0x5285, 0x6306, 0x7387,
    0x8408, 0x9489, 0xA50A, 0xB58B, 0xC60C, 0xD68D, 0xE70E, 0xF78F,
)  # fmt: skip


def qlc_osc_channel(path: str) -> int:
    """Raw channel number as stored in QLC+ project/profile files."""
    crc = 0xFFFF
    for byte in path.encode("utf-8"):
        crc = ((crc >> 4) & 0x0FFF) ^ _TABLE[(crc ^ byte) & 0x0F]
        crc = ((crc >> 4) & 0x0FFF) ^ _TABLE[(crc ^ (byte >> 4)) & 0x0F]
    return (~crc) & 0xFFFF


def qlc_ui_channel(path: str) -> int:
    """The channel number the QLC+ UI displays (raw + 1), for integrators binding VC widgets by hand."""
    return qlc_osc_channel(path) + 1
