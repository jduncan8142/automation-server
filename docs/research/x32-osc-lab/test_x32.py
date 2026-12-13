"""Executable verification of the claims in docs/research/x32-osc.md.

Run:  .venv/bin/python lab/test_x32.py
"""
import asyncio
import math
import struct
import sys
import time

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from pythonosc.dispatcher import Dispatcher  # noqa: E402
from pythonosc.osc_message_builder import OscMessageBuilder, build_msg  # noqa: E402
from pythonosc.osc_server import AsyncIOOSCUDPServer  # noqa: E402

import mock_x32  # noqa: E402
from x32lib import (X32Client, db_to_float, decode, encode, float_to_db,  # noqa: E402
                    quantize)

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


# 1. python-osc AsyncIOOSCUDPServer: one socket sends AND receives ------------
class Echo(asyncio.DatagramProtocol):
    def connection_made(self, t):
        self.t = t

    def datagram_received(self, data, addr):
        self.t.sendto(data, addr)  # reply to sender IP:port, like the X32


async def t_single_socket_python_osc():
    loop = asyncio.get_running_loop()
    echo_t, _ = await loop.create_datagram_endpoint(Echo, local_addr=("127.0.0.1", 0))
    echo_addr = echo_t.get_extra_info("sockname")
    got = asyncio.Event()
    seen = []
    disp = Dispatcher()
    def on_fader(addr, *vals):  # NB: a non-None return value would be SENT BACK by python-osc
        seen.append((addr, vals))
        got.set()
    disp.map("/ch/01/mix/fader", on_fader)
    srv = AsyncIOOSCUDPServer(("127.0.0.1", 0), disp, loop)
    transport, _ = await srv.create_serve_endpoint()
    local = transport.get_extra_info("sockname")
    transport.sendto(build_msg("/ch/01/mix/fader", 0.5).dgram, echo_addr)
    await asyncio.wait_for(got.wait(), 1)
    check("python-osc AsyncIOOSCUDPServer single socket send+receive", seen,
          f"local={local} echo={echo_addr} got={seen}")
    # /node replies have no leading '/', python-osc's dispatcher silently drops them
    nodes = []
    def on_any(addr, *vals):
        nodes.append(addr)
    disp.set_default_handler(on_any)
    transport.sendto(encode("/ch/02/mix/fader", 0.25), echo_addr)  # control: normal msg IS handled
    await asyncio.sleep(0.1)
    check("default handler sees normal messages", nodes == ["/ch/02/mix/fader"], str(nodes))
    nodes.clear()
    transport.sendto(b"node\x00\x00\x00\x00" + encode("/node", "/ch/01/config x")[8:], echo_addr)
    await asyncio.sleep(0.2)
    check("python-osc Dispatcher drops X32 'node' replies (needs patch)", nodes == [],
          f"handled={nodes}")
    transport.close()
    echo_t.close()


# 2. encoding pitfalls ---------------------------------------------------------
def t_encoding():
    b = OscMessageBuilder("/main/st/mix/on"); b.add_arg(True)
    check("python-osc infers True -> ',T' (no payload) - wrong for X32",
          b.build().dgram == b"/main/st/mix/on\x00,T\x00\x00")
    b = OscMessageBuilder("/main/st/mix/fader"); b.add_arg(1)
    check("python-osc infers int 1 -> ',i' - not ',f'", b",i\x00\x00" in b.build().dgram)
    check("/xremote encodes as '/xremote\\0\\0\\0\\0,\\0\\0\\0' (OSC1.0, accepted p.11)",
          encode("/xremote") == b"/xremote\x00\x00\x00\x00,\x00\x00\x00")
    # doc p.13: +3 dB on ch01 -> 2f63682f30312f6d69782f6661646572000000002c6600003f5334cd
    d = encode("/ch/01/mix/fader", db_to_float(3.0)).hex()
    check("db_to_float(+3) bytes match doc p.13 example", d ==
          "2f63682f30312f6d69782f6661646572000000002c6600003f5334cd", d)
    try:
        encode("/main/st/mix/on", True)
        check("encode() rejects bools", False)
    except TypeError:
        check("encode() rejects bools", True)


# 3. dB conversion vs doc fader table (doc p.145, index -> float -> node value) ---
def t_db():
    table = {1: (0.0, -math.inf), 2: (0.0010, -89.5), 65: (0.0626, -60.0), 257: (0.2502, -30.0),
             513: (0.5005, -10.0), 768: (0.7498, 0.0), 769: (0.7507, 0.0), 1024: (1.0, 10.0)}
    ok = True
    for idx, (fl, db) in table.items():
        f = (idx - 1) / 1023
        if abs(round(f, 4) - fl) > 1e-9 or (db != -math.inf and round(float_to_db(f), 1) != db):
            ok = False
            print("   mismatch", idx, f, float_to_db(f))
    check("fader index i -> float (i-1)/1023 -> dB matches doc table", ok)
    # doc p.80: '/ ,s "ch/01/mix/fader -85.4"' is kept as -85.3
    ours = round(float_to_db(db_to_float(-85.4)), 1)
    docf = int(((-85.4 + 90) / 480) * 1023.5) / 1023.0   # doc p.131 'optional rounding'
    check("round-to-nearest gives -85.3 like the console (doc p.80)", ours == -85.3,
          f"ours={ours} doc_formula={round(float_to_db(docf), 1)}")
    check("0 dB -> 0.7498 (k=767), +10 -> 1.0, -inf -> 0.0",
          round(db_to_float(0), 4) == 0.7498 and db_to_float(10) == 1.0 and db_to_float(-math.inf) == 0.0)
    rt = all(abs(quantize(db_to_float(float_to_db(k / 1023))) - k / 1023) < 1e-12 for k in range(1, 1024))
    check("float->dB->float round-trips all 1023 non-zero steps", rt)


# 4. client against mock -------------------------------------------------------
async def start_mock(port=0, **kw):
    t, p = await mock_x32.serve("127.0.0.1", port, **kw)
    return t, p, t.get_extra_info("sockname")[1]


async def t_client_basic():
    mt, mock, port = await start_mock(xremote_ttl=1.0)
    a = X32Client("127.0.0.1", port, keepalive=0.3, offline_after=1.0)
    b = X32Client("127.0.0.1", port, keepalive=0.3)
    c = X32Client("127.0.0.1", port, keepalive=3600)  # sends /xremote once only
    await a.start(); await b.start(); await c.start()
    info = await a.query("/info")
    status = await a.query("/status")
    check("/info and /status replies arrive on the sending socket", info and status, f"{info} {status}")
    fader = (await a.query("/main/st/mix/fader"))[0]
    check("GET /main/st/mix/fader -> ',f' float", isinstance(fader, float), str(fader))
    name = await a.node("ch/01/config")
    check("/node reply ('node' address) decoded after patch", name.startswith("/ch/01/config"), repr(name))

    a_seen, b_seen, c_seen = [], [], []
    a.on_change.append(lambda k, v: a_seen.append((k, v)))
    b.on_change.append(lambda k, v: b_seen.append((k, v)))
    c.on_change.append(lambda k, v: c_seen.append((k, v)))
    await asyncio.sleep(0.4)
    b.set_on("/main/st/mix/on", False)
    await asyncio.sleep(0.2)
    check("SET by B is pushed to /xremote client A", ("/main/st/mix/on", 0) in a_seen, str(a_seen))
    check("SET by B is NOT echoed back to B", not any(k == "/main/st/mix/on" for k, _ in b_seen), str(b_seen))
    check("C (xremote fresh) also got it", ("/main/st/mix/on", 0) in c_seen)
    await asyncio.sleep(1.3)  # C's single /xremote has expired (ttl=1.0 s in this test)
    a_seen.clear(); c_seen.clear()
    b.set_on("/main/st/mix/on", True)
    await asyncio.sleep(0.2)
    check("expired /xremote (C) stops receiving; renewed (A) still receives",
          ("/main/st/mix/on", 1) in a_seen and not c_seen, f"A={a_seen} C={c_seen}")

    # throttle: simulated finger drag, 300 moves at ~5 ms
    mock.rx_count.clear()
    t0 = time.monotonic()
    for i in range(300):
        b.set_fader("/main/st/mix/fader", i / 299)
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.1)
    dur = time.monotonic() - t0
    sent = mock.rx_count.get("/main/st/mix/fader", 0)
    final = mock.params["/main/st/mix/fader"][1]
    check("Coalescer: 300 UI moves -> ~30 Hz on the wire, final value delivered",
          sent < 300 / 3 and final == 1.0, f"{sent} packets in {dur:.2f}s, final={final}")

    # offline / online detection
    events = []
    a.on_online.append(lambda v: events.append((round(time.monotonic(), 2), v)))
    mt.close()
    t_off = time.monotonic()
    while a.online and time.monotonic() - t_off < 5:
        await asyncio.sleep(0.05)
    check("client detects console offline", not a.online, f"after {time.monotonic() - t_off:.2f}s")
    mt2, mock2, _ = await start_mock(port=port, xremote_ttl=1.0)
    t_on = time.monotonic()
    while not a.online and time.monotonic() - t_on < 5:
        await asyncio.sleep(0.05)
    check("client detects console back online", a.online, f"after {time.monotonic() - t_on:.2f}s")
    for cl in (a, b, c):
        await cl.close()
    mt2.close()


async def t_packet_loss():
    mt, mock, port = await start_mock(drop=0.3)
    cl = X32Client("127.0.0.1", port, keepalive=3600, query_timeout=0.1, query_retries=8)
    await cl.start()
    ok = 0
    for i in range(1, 21):
        try:
            await cl.query(f"/ch/{i:02d}/mix/fader")
            ok += 1
        except TimeoutError:
            pass
    check("GET with retries survives 30% loss each way", ok >= 19, f"{ok}/20")
    await cl.close()
    mt.close()


async def main():
    await t_single_socket_python_osc()
    t_encoding()
    t_db()
    await t_client_basic()
    await t_packet_loss()
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    sys.exit(1 if failed else 0)


asyncio.run(main())
