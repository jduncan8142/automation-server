"""QLC+ OSC path -> input channel number (port of plugins/interfaces/utils.h Utils::getChecksum).

QLC+ 4.14.4 maps every incoming OSC path to a 16-bit input "channel" with a nibble-table
CRC-16 (the ISO 3309 / X.25 variant Qt's qChecksum uses). Multi-argument messages are
split into "<path>_0", "<path>_1", ... before hashing (osccontroller.cpp:367-377).

Verification (run with the QLC+ source tree):
    python -I osc_channel_hash.py <qlcplus>/resources/inputprofiles/TouchOSC-*.qxi \
                                  <qlcplus>/resources/inputprofiles/Lemur-*.qxi
On QLC+_4.14.4 this printed "ok 307 bad 0" (every OSC channel number in the bundled
profiles matches) and the standard CRC-16/X-25 check value 0x906e for "123456789".
"""

from __future__ import annotations

import pathlib
import re
import sys

_TBL = (0x0000, 0x1081, 0x2102, 0x3183, 0x4204, 0x5285, 0x6306, 0x7387,
        0x8408, 0x9489, 0xA50A, 0xB58B, 0xC60C, 0xD68D, 0xE70E, 0xF78F)


def qlc_osc_channel(path: str) -> int:
    """Raw channel number as stored in .qxi/.qxw files (the QLC+ UI shows this + 1)."""
    crc = 0xFFFF
    for c in path.encode("utf-8"):
        crc = ((crc >> 4) & 0x0FFF) ^ _TBL[(crc ^ c) & 15]
        c >>= 4
        crc = ((crc >> 4) & 0x0FFF) ^ _TBL[(crc ^ c) & 15]
    return (~crc) & 0xFFFF


if __name__ == "__main__":
    print("x25 check", hex(qlc_osc_channel("123456789")))   # expect 0x906e
    ok = bad = 0
    for f in sys.argv[1:]:
        txt = pathlib.Path(f).read_text()
        for num, name in re.findall(r'<Channel Number="(\d+)">\s*<Name>([^<]+)</Name>', txt):
            if not name.startswith("/"):
                continue
            if qlc_osc_channel(name) == int(num):
                ok += 1
            else:
                bad += 1
                print("MISMATCH", f, name, num, qlc_osc_channel(name))
    print("ok", ok, "bad", bad)
