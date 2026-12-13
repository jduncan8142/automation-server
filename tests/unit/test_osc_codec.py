"""OSC codec: explicit type tags, rejected types, the X32 /node patch, and fuzzing."""

from __future__ import annotations

import random
import struct

import pytest
from pythonosc.osc_message_builder import OscMessageBuilder

from automation_server.drivers.common.osc import OscEncodeError, OscMessage, decode, encode


def test_type_tags_are_explicit() -> None:
    dgram = encode("/ch/01/mix/fader", 0.75)
    assert b",f\x00\x00" in dgram
    assert b",i\x00\x00" in encode("/ch/01/mix/on", 1)
    assert b",s\x00\x00" in encode("/load", "scene")[8:]
    assert b",sif" in encode("/x", "a", 1, 0.5)
    assert b",b" in encode("/blob", b"\x01\x02")


@pytest.mark.parametrize(
    ("address", "args"),
    [
        ("/main/st/mix/fader", (0.7498,)),
        ("/load", ("scene", 3)),
        ("/xinfo", ()),
        ("/ch/01/config/name", ("Vox",)),
    ],
)
def test_round_trip(address: str, args: tuple[object, ...]) -> None:
    msg = decode(encode(address, *args))
    assert msg is not None
    assert msg.address == address
    assert len(msg.args) == len(args)
    for got, want in zip(msg.args, args, strict=True):
        if isinstance(want, float):
            assert got == pytest.approx(want, abs=1e-6)
        else:
            assert got == want


def test_bool_is_rejected() -> None:
    with pytest.raises(OscEncodeError):
        encode("/ch/01/mix/on", True)


@pytest.mark.parametrize(
    "arg", [2**31, -(2**31) - 1, float("nan"), float("inf"), 1e39, None, [1], {"a": 1}, "café", "a\x00b"]
)
def test_unsafe_arguments_are_rejected(arg: object) -> None:
    with pytest.raises(OscEncodeError):
        encode("/x", arg)  # type: ignore[arg-type]


@pytest.mark.parametrize("address", ["", "x", "no/slash", "/with space", "/hash#", "/café", "/nul\x00"])
def test_bad_addresses_are_rejected(address: str) -> None:
    with pytest.raises(OscEncodeError):
        encode(address)


def test_int32_bounds_are_accepted() -> None:
    assert decode(encode("/i", 2**31 - 1, -(2**31))) == OscMessage("/i", (2**31 - 1, -(2**31)))


def test_x32_node_reply_is_patched() -> None:
    builder = OscMessageBuilder(address="/node")
    builder.add_arg('/ch/01/config "Vox" 1 YE 1\n', "s")
    raw = b"node\x00\x00\x00\x00" + builder.build().dgram[8:]  # what the console actually sends
    msg = decode(raw)
    assert msg is not None
    assert msg.address == "/node"
    assert str(msg.first).startswith("/ch/01/config")


def test_true_false_tags_decode() -> None:
    builder = OscMessageBuilder(address="/flags")
    builder.add_arg(True)
    builder.add_arg(False)
    assert decode(builder.build().dgram) == OscMessage("/flags", (True, False))


@pytest.mark.parametrize(
    "data",
    [b"", b"/", b"/abc", b"#bundle\x00" + b"\x00" * 8, b"\x00\x00\x00\x00", b"/x\x00\x00,z\x00\x00", b"node"],
)
def test_garbage_returns_none(data: bytes) -> None:
    assert decode(data) is None


def test_non_bytes_returns_none() -> None:
    assert decode("not bytes") is None  # type: ignore[arg-type]


def test_fuzz_random_datagrams_never_raise() -> None:
    rng = random.Random(1234)
    for _ in range(5000):
        size = rng.choice([0, 1, 3, 4, 7, 8, 12, 16, 20, 24, 32, 64, 128])
        data = bytes(rng.getrandbits(8) for _ in range(size))
        if rng.random() < 0.5 and data:
            data = b"/" + data[1:]  # get past the cheap prefix check more often
        result = decode(data)
        assert result is None or isinstance(result, OscMessage)


def test_fuzz_truncated_and_mutated_valid_messages_never_raise() -> None:
    rng = random.Random(99)
    samples = [
        encode("/main/st/mix/fader", 0.5),
        encode("/load", "scene", 12),
        encode("/ch/01/config/name", "Lead vocal"),
        encode("/x", b"\x00" * 9, 1, 2.0, "s"),
    ]
    for dgram in samples:
        for cut in range(len(dgram)):
            result = decode(dgram[:cut])
            assert result is None or isinstance(result, OscMessage)
        for _ in range(500):
            mutated = bytearray(dgram)
            for _ in range(rng.randint(1, 4)):
                mutated[rng.randrange(len(mutated))] = rng.getrandbits(8)
            result = decode(bytes(mutated))
            assert result is None or isinstance(result, OscMessage)


def _dgram(address: bytes, tags: bytes, payload: bytes) -> bytes:
    def pad(b: bytes) -> bytes:
        b += b"\x00"
        return b + b"\x00" * (-len(b) % 4)

    return pad(address) + pad(b"," + tags) + payload


@pytest.mark.parametrize(
    "raw",
    [
        _dgram(b"/f", b"ff", struct.pack(">ff", float("nan"), float("inf"))),  # non-finite floats
        _dgram(b"/d", b"d", struct.pack(">d", 0.5)),  # 64-bit double: no device sends it
        _dgram(b"/h", b"h", struct.pack(">q", 2**62)),  # int64
        _dgram(b"/b", b"b", struct.pack(">i", -4)),  # negative blob size
        _dgram(b"/b", b"b", struct.pack(">i", 400) + b"\x00" * 4),  # blob longer than the datagram
        _dgram(b"/i", b"i", struct.pack(">ii", 1, 2)),  # trailing bytes
        _dgram(b"/i", b"ii", struct.pack(">i", 1)),  # truncated
    ],
)
def test_hostile_datagrams_decode_to_none(raw: bytes) -> None:
    assert decode(raw) is None


def test_well_formed_arguments_still_decode() -> None:
    payload = struct.pack(">if", 7, 0.5) + b"hi\x00\x00" + struct.pack(">i", 3) + b"abc\x00"
    msg = decode(_dgram(b"/x", b"ifsbTFN", payload))
    assert msg is not None and msg.args == (7, 0.5, "hi", b"abc", True, False, None)
