# Prepare a Behringer X32 / Midas M32 for the panels

The `x32.osc` driver talks OSC over UDP 10023 to any X32 or M32 model (architecture §5.3). The console
has **no authentication**: whoever can send it UDP can mute the mains or push any fader past the panel
caps. Network isolation is the security control, so the console sits on a device VLAN that **only the
server and the engineers' workstations** can reach, never the kiosks' or the guest network.

## 1. Network

- Give the console a **static IP** on the device VLAN (Setup → Network on the console), e.g.
  `192.168.50.10`. Note it in the seed's device `host`.
- Block UDP 10023 to the console from every other network (switch/router ACL), in particular the kiosk
  VLAN: see the network layout in [install-server.md](install-server.md#network-layout). Hardware
  acceptance N1 checks it from a kiosk wall port.
- The server must reach **UDP 10023** on the console; the console replies to the server's source
  address and port, so no inbound firewall rule is needed on the server for the console's replies.
- No routing, NAT or Wi-Fi bridging between server and console if you can avoid it: UDP loss is silent
  (the driver retries reads and confirms writes, but a lossy link shows as "degraded").

## 2. Decide what the panels control

Panels reference **controls**, never console addresses; the seed binds each control to an address.
Addresses the driver accepts (an allowlist, nothing else is ever sent):

| What | Address | Notes |
|---|---|---|
| Main stereo fader / on | `/main/st/mix/fader`, `/main/st/mix/on` | `on` = 1 means **unmuted**; the driver inverts it, so a control's `true` always means muted |
| Mono/centre | `/main/m/mix/fader`, `/main/m/mix/on` | |
| DCA 1–8 | `/dca/N/fader`, `/dca/N/on` | the usual choice for "Mics" and "Music" strips |
| Mix bus 01–16 | `/bus/NN/mix/fader`, `/bus/NN/mix/on` | |
| Matrix 01–06 | `/mtx/NN/mix/fader`, `/mtx/NN/mix/on` | e.g. a lobby/overflow zone feed |
| Channels 01–32, aux in 01–08, FX returns 01–08 | `/ch/NN/mix/...`, `/auxin/NN/mix/...`, `/fxrtn/NN/mix/...` | rarely right for a public panel |
| Mute groups 1–6 | `/config/mute/N` | 1 = muting |
| Scene / snippet recall | `scene:N`, `snippet:N` (0–99) | sent as `/load`; everything is re-read afterwards |

Recommendations:

- **Use DCAs** for zone strips (assign the channels to DCAs on the console). Then the panel never needs
  to change when inputs move around.
- Leave X32 bindings at the identity mapping (`min = 0`, `max = 1`) so the readout in dB is exact.
  **Cap** levels with the panel placement's `max_level` (0.75 = 0 dB, 0.875 ≈ +5 dB) and the control's
  `hard_max`, never by squeezing the binding.
- Ask the sound team which DCAs/matrices are free and what they carry, and write it in the seed's
  `label`s. The sample site's seed marks every assumption with `EDIT ME`
  (`examples/sample-site/seed.toml`).

## 3. Live updates (`/xremote`) and the four-client limit

The driver renews `/xremote` every 2 s, so changes made at the desk (or by X32-Edit, Mixing Station,
a show controller) appear on the panels within a moment. The console serves **at most four** such
clients. If more tools are connected, one of them stops getting updates; the driver notices (a value
changed without a push) and switches to polling every 2 s, shown as *degraded · no live updates*.

Keep the number of always-connected remote apps at three or fewer besides this server.

## 4. Own-write confirmation

The console does not echo a client's own writes. The driver reads the value back 250 ms after the last
write (`confirm_delay_s`) and only then marks the panel's state *confirmed*. The safe delay is
**UNVERIFIED** on hardware; raise `confirm_delay_s` (up to 2 s) in the device config if confirmations
fail ("Not confirmed by the console").

## 5. Device settings (seed / Admin → Devices)

```toml
[devices.console]
name = "Main console"
driver = "x32.osc"
host = "192.168.50.10"
port = 10023
# connected_socket = true     # default; false only if replies never arrive (see below)
# confirm_delay_s = 0.25
# fader_hz = 30               # max level writes per second per address
```

`connected_socket = false` is the fallback if the console turns out to reply from a port other than
10023 (then a connected socket would ignore the replies). The fallback still drops datagrams from any IP
other than the console's.

## 6. Check from the server

1. Admin → Devices: the console shows **online** within a few seconds of starting.
2. Admin → Devices → Discover lists channel, bus, DCA and matrix names from the console.
3. Move a DCA fader on the desk: the admin dashboard's slider follows within a second.
4. Move the slider on a panel: the desk fader follows and the panel's state turns confirmed.
5. Mute from the panel: the desk's mute button lights (the driver sends `on = 0`).

## 7. Test without a console

```bash
automation-server simulate x32 --port 10023      # a protocol-level X32: no echo, 4 /xremote slots, TTL
```

Point a test instance's console device at `127.0.0.1`. (Patrick-Gilles Maillot's GPL X32 emulator is
also useful for manual tests in a separate process; it is not part of this project.)

## Things to confirm on the real console

All listed in [hardware-acceptance.md](hardware-acceptance.md): replies from UDP 10023, the SET → GET
delay, sustained message rate, scene recall pushes, what X32-Edit/Mixing Station do to the four
`/xremote` slots, and whether a second socket's writes are echoed to ours. Never send `,i` to a fader:
the driver always sends faders as floats.
